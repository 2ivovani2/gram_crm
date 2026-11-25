from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from gramly_gateways import GatewayError

from gramly_welcome import gateway_rates, gateways


async def test_background_refresh_then_quotes_do_not_call_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_rates, "latest", None)
    monkeypatch.setattr(gateway_rates, "monotonic", lambda: 100.0)
    client = AsyncMock()
    client.exchange_rate.side_effect = [Decimal("90"), Decimal("1.02")]
    monkeypatch.setattr(gateway_rates, "CryptoPayClient", lambda *a, **kw: client)
    await gateway_rates.refresh()
    assert gateways.quote_currency(Decimal("900"), "USD") == 1020
    assert gateways.quote_currency(Decimal("10"), "RUB", from_usdt=True) == 90000
    assert client.exchange_rate.await_count == 2
    monkeypatch.setattr(gateway_rates, "monotonic", lambda: 220.0)
    with pytest.raises(GatewayError, match="exchange_rate_unavailable"):
        gateways.quote_currency(Decimal("900"), "USD")
    assert client.exchange_rate.await_count == 2


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "Infinity"])
async def test_invalid_refresh_keeps_previous_snapshot(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    previous = (100.0, Decimal("90"), Decimal("1.02"))
    monkeypatch.setattr(gateway_rates, "latest", previous)
    client = AsyncMock()
    client.exchange_rate.side_effect = [Decimal(bad), Decimal("1")]
    monkeypatch.setattr(gateway_rates, "CryptoPayClient", lambda *a, **kw: client)
    with pytest.raises(GatewayError, match="exchange_rate_unavailable"):
        await gateway_rates.refresh()
    assert gateway_rates.latest == previous


def test_missing_rate_is_unknown_but_rub_price_needs_no_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_rates, "latest", None)
    with pytest.raises(GatewayError, match="exchange_rate_unavailable"):
        gateways.quote_currency(Decimal("10"), "USD")
    assert gateways.quote_currency(Decimal("10"), "RUB") == 1000
