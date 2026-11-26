import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from gramly_gateways import (
    DESCRIPTION,
    GatewayError,
    Gateways,
    candidates,
    minor,
    signature_valid,
)
from gramly_gateways.client import checkout_url

EPOCH = datetime(2026, 11, 25, tzinfo=UTC)
SHOP = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize("hours,preferred", [(0, "cispay"), (6.999, "cispay"), (7, "bigpay"),
    (13.999, "bigpay"), (14, "cispay"), (24, "bigpay"), (42, "cispay")])
def test_shared_rotation_uses_elapsed_hours_not_day_or_process_start(hours, preferred):
    assert candidates("sbp", EPOCH, EPOCH + timedelta(hours=hours))[0] == preferred
    assert candidates("stripe", EPOCH, EPOCH + timedelta(hours=hours)) == ("bigpay",)
    assert candidates("cashcrypto", EPOCH, EPOCH + timedelta(hours=hours)) == ("cispay",)


def test_rotation_before_activation_and_naive_configuration():
    assert candidates("sbp", EPOCH, EPOCH - timedelta(seconds=1)) == ()
    with pytest.raises(GatewayError):
        candidates("sbp", EPOCH.replace(tzinfo=None))


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "1.001", "x", None, True])
def test_invalid_amounts(value):
    with pytest.raises(GatewayError):
        minor(value)


def test_money_and_signature_are_exact():
    assert minor("25.01") == 2501
    raw = b'{"amount":2501}'
    signature = hmac.new(b"fake", raw, hashlib.sha256).hexdigest()
    assert signature_valid("fake", raw, signature)
    assert not signature_valid("fake", raw + b" ", signature)
    assert not signature_valid("", raw, signature)
    assert minor("0", allow_zero=True) == 0


@pytest.mark.parametrize("url", ["http://bigpay24.com/pay/x", "https://evil.test/pay/x",
    "https://bigpay24.com.evil.test/pay/x", "https://user:pass@bigpay24.com/pay/x", "javascript:alert(1)"])
def test_checkout_urls_are_provider_scoped(url):
    with pytest.raises(GatewayError):
        checkout_url(url, "bigpay")


def test_bigpay_encoding_and_confirmed_is_not_paid():
    seen = []
    def handle(request):
        seen.append(request)
        data = json.loads(request.content, parse_float=Decimal)
        assert data["amount"] == Decimal("25.01")
        assert data["description"] == DESCRIPTION
        assert data["clientCommissionSharePercent"] == 100
        return httpx.Response(200, json={"external_id": "test-id", "amount": "25.01", "base_amount": "25.01",
            "client_commission_share_percent": "100", "is_test": True, "currency": "USD",
            "paylink": "https://checkout.stripe.com/c/test"})
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Gateways(client, big_key="sk_test_fake", is_test=True)
            external, _, _ = await gateway.create("bigpay", method="stripe", order_id="h_test", amount=2501,
                currency="USD", customer_id="h_1")
            raw = {"external_id": external, "amount": "25.01", "currency": "USD", "status": "CONFIRMED"}
            assert gateway.verify("bigpay", raw, external_id=external, order_id="h_test", amount=2501,
                currency="USD", method="stripe") == "pending"
            raw["status"] = "COMPLETED"
            assert gateway.verify("bigpay", raw, external_id=external, order_id="h_test", amount=2501,
                currency="USD", method="stripe") == "paid"
    asyncio.run(check())
    assert len(seen) == 1 and seen[0].url.path == "/api/v1/create_stripe_paylink"


def test_cispay_checks_fee_configuration_and_raw_signature():
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"store_id": SHOP, "is_active": True, "payment_methods": [
                {"payment_method": "SBP", "is_active": True, "customer_fee_share_percent": 10000}]})
        data = json.loads(request.content)
        assert data["amount"] == 7000 and data["currency"] == "RUB" and data["payment_method"] == "SBP"
        assert data["description"] == DESCRIPTION
        return httpx.Response(201, json={"id": "native-id", "order_id": "c_test", "amount": 7000,
            "charged_amount": 7420, "payment_url": "https://cispay.app/pay/test"})
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Gateways(client, shop_id=SHOP, cis_key="cis_sec_fake", is_test=False)
            await gateway.create("cispay", method="sbp", order_id="c_test", amount=7000,
                currency="RUB", customer_id="c_1")
            raw = {"id": "native-id", "order_id": "c_test", "amount": 7000, "currency": "RUB",
                "is_sandbox": True, "payment_method": "SBP", "status": "PAID"}
            with pytest.raises(GatewayError):
                gateway.verify("cispay", raw, external_id="native-id", order_id="c_test", amount=7000,
                    currency="RUB", method="sbp")
            raw["is_sandbox"] = False
            assert gateway.verify("cispay", raw, external_id="native-id", order_id="c_test", amount=7000,
                currency="RUB", method="sbp") == "paid"
    asyncio.run(check())
    assert len(calls) == 2


def test_timeout_is_ambiguous_and_does_not_create_again():
    calls = []
    def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("fake", request=request)
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Gateways(client, big_key="sk_live_fake")
            with pytest.raises(GatewayError) as error:
                await gateway.create("bigpay", method="stripe", order_id="h_test", amount=2500,
                    currency="USD", customer_id="h_1")
            assert error.value.ambiguous
    asyncio.run(check())
    assert len(calls) == 1


def test_cispay_preference_is_strict_for_supported_methods_and_keeps_stripe():
    from types import SimpleNamespace

    from gramly_gateways.runtime import available, providers
    settings = SimpleNamespace(gateway_cispay_preferred=True, gateways_enabled=True,
        gateway_methods=['sbp', 'card', 'cashcrypto', 'stripe'], gateway_rotation_epoch=EPOCH,
        gateway_cispay_shop_id=SHOP, gateway_cispay_api_key='fake-cis',
        gateway_bigpay_api_key='sk_test_fake', gateway_test=True)
    assert all(providers(settings, method) == ('cispay',) for method in ['sbp', 'card', 'cashcrypto'])
    assert providers(settings, 'stripe') == ('bigpay',)
    assert all(available(settings, method) for method in settings.gateway_methods)
    settings.gateway_cispay_api_key = ''
    assert not available(settings, 'sbp')
    assert available(settings, 'stripe')
