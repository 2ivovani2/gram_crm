"""Small bounded Crypto Pay adapter. Adapted from Hello's pure HTTP helper.

Protocol: https://help.send.tg/en/articles/10279948-crypto-pay-api
No global Hello settings, provider errors, response bodies or tokens are logged.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

_TOTAL_TIMEOUT_SECONDS = 8
_MAX_RESPONSE_BYTES = 1_048_576
_READ_METHODS = {"getInvoices", "getExchangeRates", "getBalance", "getTransfers"}


class CryptoPayError(Exception):
    def __init__(self, code: str = "crypto_pay_unavailable", *, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.ambiguous = ambiguous


def decimal_value(value: Any, *, zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or (not zero and not result):
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise CryptoPayError("crypto_pay_invalid_amount") from None


def webhook_signature_valid(token: str, body: bytes, signature: str) -> bool:
    if not token or len(signature) != 64 or not signature.isascii():
        return False
    secret = hashlib.sha256(token.encode()).digest()
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class CryptoPay:
    def __init__(self, client: httpx.AsyncClient, token: str, base_url: str):
        self.client, self.token, self.base_url = client, token, base_url.rstrip("/")

    async def call(self, method: str, payload: dict | None = None) -> Any:
        if not self.token:
            raise CryptoPayError("crypto_pay_not_configured")
        # Unknown methods are conservatively treated as writes; this adapter never retries.
        may_write = method not in _READ_METHODS
        try:
            # HTTPX's inactivity timeout alone does not bound a continually dripping body.
            async with asyncio.timeout(_TOTAL_TIMEOUT_SECONDS):
                async with self.client.stream("POST", f"{self.base_url}/api/{method}",
                        json=payload or {}, headers={"Crypto-Pay-API-Token": self.token}, timeout=8) as response:
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65_536):
                        if len(content) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise ValueError
                        content.extend(chunk)
                    body = json.loads(content)
                    if not isinstance(body, dict) or body.get("ok") is not True:
                        raise ValueError
                    return body["result"]
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise CryptoPayError() from None
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError):
            raise CryptoPayError(ambiguous=may_write) from None

    async def create_invoice(self, amount: str, payload: str, title: str, ttl: int) -> dict:
        result = await self.call("createInvoice", {"currency_type": "fiat", "fiat": "USD",
            "amount": amount, "accepted_assets": "USDT,TON", "payload": payload,
            "description": title[:1024], "allow_anonymous": False, "expires_in": ttl})
        if (not isinstance(result, dict) or type(result.get("invoice_id")) is not int
                or result["invoice_id"] <= 0):
            raise CryptoPayError("crypto_pay_invalid_invoice", ambiguous=True)
        return result

    async def invoices(self, *, invoice_id: str | None = None, offset: int = 0) -> list[dict]:
        result = await self.call("getInvoices", {"invoice_ids": invoice_id, "offset": offset,
            "count": 1 if invoice_id else 100})
        items = result.get("items") if isinstance(result, dict) else result
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise CryptoPayError("crypto_pay_invalid_invoice")
        return items

    async def rate(self, source: str, target: str = "USD") -> Decimal:
        if source == target:
            return Decimal(1)
        values = await self.call("getExchangeRates")
        if isinstance(values, list):
            for row in values:
                if (isinstance(row, dict) and row.get("source") == source and row.get("target") == target
                        and row.get("is_valid") is not False):
                    return decimal_value(row.get("rate"))
        raise CryptoPayError("crypto_pay_rate_unavailable")

    async def balance(self) -> Decimal:
        values = await self.call("getBalance")
        if isinstance(values, list):
            for row in values:
                if isinstance(row, dict) and row.get("currency_code") == "USDT":
                    return decimal_value(row.get("available"), zero=True)
        raise CryptoPayError("crypto_pay_balance_unavailable")

    async def transfer(self, user_id: int, amount: str, spend_id: str) -> dict:
        result = await self.call("transfer", {"user_id": user_id, "asset": "USDT", "amount": amount,
            "spend_id": spend_id, "comment": "GramlyPartners · выплата"})
        if not isinstance(result, dict):
            raise CryptoPayError("crypto_pay_invalid_transfer", ambiguous=True)
        return result

    async def get_transfer(self, spend_id: str) -> dict | None:
        result = await self.call("getTransfers", {"spend_id": spend_id, "count": 1})
        items = result.get("items") if isinstance(result, dict) else result
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise CryptoPayError("crypto_pay_invalid_transfer")
        if not items:
            return None
        if len(items) != 1 or items[0].get("spend_id") != spend_id:
            raise CryptoPayError("crypto_pay_invalid_transfer")
        return items[0]
