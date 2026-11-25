"""Refresh FX outside owner transactions; stale rates never create a quote."""
import asyncio
import logging
from decimal import Decimal
from time import monotonic

from gramly_gateways import GatewayError

from .config import get_settings
from .crypto_pay import CryptoPayClient

latest: tuple[float, Decimal, Decimal] | None = None
logger = logging.getLogger(__name__)


def rate(currency: str) -> Decimal:
    if latest is None or monotonic() - latest[0] >= 120:
        raise GatewayError("exchange_rate_unavailable")
    return {"RUB": latest[1], "USD": latest[2]}[currency]


async def refresh() -> None:
    global latest
    settings = get_settings()
    client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url, timeout=5)
    rub = await client.exchange_rate("USDT", "RUB")
    usd = await client.exchange_rate("USDT", "USD")
    if not all(value.is_finite() and value > 0 for value in (rub, usd)):
        raise GatewayError("exchange_rate_unavailable")
    latest = monotonic(), rub, usd


async def serve(stop: asyncio.Event) -> None:
    while not stop.is_set():
        if get_settings().gateways_enabled:
            try:
                await refresh()
            except Exception as exc:
                logger.warning("gateway_rates_unavailable class=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except TimeoutError:
            pass
