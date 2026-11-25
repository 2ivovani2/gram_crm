from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx

DESCRIPTION = "Пополнение баланса Gramly"
METHODS = {"cispay": {"sbp", "card", "cashcrypto"}, "bigpay": {"sbp", "stripe"}}


class GatewayError(Exception):
    def __init__(self, code: str, *, ambiguous: bool = False, unavailable: bool = False):
        super().__init__(code)
        self.code, self.ambiguous, self.unavailable = code, ambiguous, unavailable


def minor(value: Any, *, allow_zero: bool = False) -> int:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero) or amount * 100 != (amount * 100).to_integral_value():
            raise ValueError
        result = int(amount * 100)
        if result > 9999999999999999:
            raise ValueError
        return result
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise GatewayError("invalid_amount") from None


def candidates(method: str, epoch: datetime, now: datetime | None = None) -> tuple[str, ...]:
    if epoch.tzinfo is None:
        raise GatewayError("rotation_epoch_requires_timezone")
    now = now or datetime.now(UTC)
    if now < epoch:
        return ()
    slot = int((now - epoch).total_seconds()) // (7 * 60 * 60)
    order = ("cispay", "bigpay") if slot % 2 == 0 else ("bigpay", "cispay")
    return tuple(provider for provider in order if method in METHODS[provider])


def signature_valid(secret: str, body: bytes, signature: str) -> bool:
    return bool(secret and len(signature) == 64 and hmac.compare_digest(
        hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), signature))


def checkout_url(raw: Any, provider: str) -> str:
    if not isinstance(raw, str):
        raise GatewayError("invalid_checkout_url", ambiguous=True)
    if provider == "bigpay" and raw.startswith("/pay/"):
        raw = "https://bigpay24.com" + raw
    elif provider == "bigpay" and raw.startswith("/test-pay/"):
        raw = "https://bigpay24.com" + raw
    try:
        url = urlsplit(raw)
        hosts = {"cispay.app", "api.cispay.app", "pay.cispay.app"} if provider == "cispay" else {
            "bigpay24.com", "checkout.stripe.com"}
        if (url.scheme != "https" or url.hostname not in hosts or url.port not in {None, 443}
                or url.username or url.password or not url.path.strip("/")):
            raise ValueError
    except ValueError:
        raise GatewayError("invalid_checkout_url", ambiguous=True) from None
    return raw


class Gateways:
    def __init__(self, client: httpx.AsyncClient, *, shop_id: str = "", cis_key: str = "",
                 big_key: str = "", is_test: bool = False) -> None:
        self.client, self.shop_id, self.cis_key, self.big_key, self.is_test = (
            client, shop_id, cis_key, big_key, is_test)

    def configured(self, provider: str) -> bool:
        if provider == "cispay":
            return bool(self.shop_id and self.cis_key)
        return bool(self.big_key and self.big_key.startswith("sk_test_" if self.is_test else "sk_live_"))

    async def request(self, provider: str, path: str, *, data: dict[str, Any] | None = None, params: dict[str, Any] | None = None, creating: bool = False) -> dict[str, Any]:
        if not self.configured(provider):
            raise GatewayError("provider_unconfigured", unavailable=True)
        headers = ({"X-Shop-ID": self.shop_id, "X-Api-Key": self.cis_key} if provider == "cispay"
                   else {"X-API-Key": self.big_key})
        base = "https://api.cispay.app" if provider == "cispay" else "https://bigpay24.com/api/v1"
        try:
            # BigPay expects a JSON number in major units. Encode its decimal token without float arithmetic.
            content = None
            if data is not None:
                content = "{" + ",".join(json.dumps(k) + ":" + (
                    format(Decimal(str(v)), ".2f") if provider == "bigpay" and k == "amount" else json.dumps(v))
                    for k, v in data.items()) + "}"
                headers["Content-Type"] = "application/json"
            response = await self.client.request("POST" if data is not None else "GET", base + path,
                headers=headers, content=content, params=params, follow_redirects=False,
                timeout=httpx.Timeout(15, connect=3))
        except httpx.TransportError:
            raise GatewayError("provider_transport", ambiguous=creating) from None
        if response.status_code >= 400:
            # A server failure can happen after the provider has accepted the request.
            raise GatewayError("provider_http_" + str(response.status_code),
                               ambiguous=creating and (response.status_code >= 500 or response.status_code in {400, 409}),
                               unavailable=response.status_code in {401, 403, 429})
        if response.status_code not in {200, 201}:
            raise GatewayError("provider_status_invalid", ambiguous=creating)
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
        except (ValueError, TypeError):
            raise GatewayError("provider_response_invalid", ambiguous=creating) from None
        return result

    async def capabilities(self) -> set[str]:
        raw = await self.request("cispay", "/store/capabilities")
        if raw.get("store_id") != self.shop_id or raw.get("is_active") is not True:
            raise GatewayError("store_inactive", unavailable=True)
        methods = raw.get("payment_methods")
        if not isinstance(methods, list) or any(not isinstance(row, dict) for row in methods):
            raise GatewayError("provider_response_invalid")
        return {row["payment_method"] for row in methods
                if row.get("payment_method") in {"SBP", "CARD", "CRYPTO"}
                and row.get("is_active") is True and row.get("customer_fee_share_percent") == 10000}

    async def create(self, provider: str, *, method: str, order_id: str, amount: int, currency: str, customer_id: str, ttl: int = 900) -> tuple[str, str, dict[str, Any]]:
        if type(amount) is not int or amount <= 0 or currency not in {"RUB", "USD"}:
            raise GatewayError("invalid_quote")
        if method not in METHODS.get(provider, ()) or currency != ("RUB" if method in {"sbp", "card"} else "USD"):
            raise GatewayError("invalid_method_currency")
        if provider == "cispay":
            native = {"sbp": "SBP", "card": "CARD", "cashcrypto": "CRYPTO"}[method]
            if native not in await self.capabilities():
                raise GatewayError("method_or_customer_fee_unavailable", unavailable=True)
            if method == "card" and amount < 5000:
                raise GatewayError("card_minimum_50_rub")
            raw = await self.request(provider, "/payments", creating=True, data={
                "amount": amount, "currency": currency, "payment_method": native,
                "order_id": order_id, "customer_id": customer_id, "description": DESCRIPTION})
            if (raw.get("order_id") != order_id or type(raw.get("amount")) is not int
                    or raw["amount"] != amount or not isinstance(raw.get("id"), str)):
                raise GatewayError("invoice_mismatch", ambiguous=True)
            return raw["id"], checkout_url(raw.get("payment_url"), provider), raw
        path = "/create_stripe_paylink" if method == "stripe" else "/create_paylink"
        raw = await self.request(provider, path, creating=True, data={
            "amount": str(Decimal(amount) / 100), "currency": currency, "description": DESCRIPTION,
            "metadata": {"gramly_order_id": order_id}, "ttlMinutes": max(1, ttl // 60),
            "clientCommissionSharePercent": 100})
        try:
            valid = (minor(raw.get("base_amount")) == amount and minor(raw.get("amount")) >= amount
                     and Decimal(str(raw.get("client_commission_share_percent"))) == 100
                     and raw.get("is_test") is self.is_test)
        except (GatewayError, InvalidOperation):
            valid = False
        if (not valid or raw.get("currency") != currency or not isinstance(raw.get("external_id"), str)):
            raise GatewayError("invoice_mismatch", ambiguous=True)
        external = raw["external_id"]
        return external, checkout_url(raw.get("paylink"), provider), raw

    async def bind(self, provider: str, external_id: str, method: str) -> dict[str, Any]:
        if provider == "bigpay" and method == "sbp":
            raw = await self.request(provider, "/get_requisites", data={"external_id": external_id, "type": "sbp"})
            if raw.get("external_id") != external_id or raw.get("currency") != "RUB":
                raise GatewayError("invoice_verification_mismatch")
            minor(raw.get("amount"))
            return raw
        return {}

    async def status(self, provider: str, *, external_id: str | None = None, order_id: str | None = None) -> dict[str, Any]:
        if provider == "cispay":
            return await self.request(provider, "/payments/status",
                                      params={"id": external_id} if external_id else {"order_id": order_id})
        if not external_id:
            raise GatewayError("invoice_creation_unknown", ambiguous=True)
        return await self.request(provider, "/check_status", data={"external_id": external_id})

    def verify(self, provider: str, raw: dict[str, Any], *, external_id: str, order_id: str, amount: int, currency: str, method: str, charged_amount: int | None = None) -> str:
        if provider == "cispay":
            if (raw.get("id") != external_id or raw.get("order_id") != order_id
                    or type(raw.get("amount")) is not int or raw["amount"] != amount
                    or raw.get("currency") != currency or raw.get("is_sandbox") is not self.is_test
                    or raw.get("payment_method") != {"sbp": "SBP", "card": "CARD", "cashcrypto": "CRYPTO"}[method]):
                raise GatewayError("invoice_verification_mismatch")
            return {"PENDING": "pending", "PAID": "paid", "FAILED": "failed", "EXPIRED": "expired",
                    "REFUNDED": "refunded"}.get(raw.get("status"), "review")
        if (raw.get("external_id") != external_id or minor(raw.get("amount")) != (charged_amount or amount)
                or raw.get("currency") != currency):
            raise GatewayError("invoice_verification_mismatch")
        return {"PENDING": "pending", "CONFIRMED": "pending", "COMPLETED": "paid",
                "EXPIRED": "expired", "CANCELLED": "failed"}.get(raw.get("status"), "review")
