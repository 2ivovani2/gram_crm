import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest

from gramly_gateways import GatewayError
from gramly_gateways.webhooks import cis_hint


def signed(data):
    raw = json.dumps(data, separators=(",", ":")).encode()
    return raw, hmac.new(b"cis_sec_fake", raw, hashlib.sha256).hexdigest()


def payload():
    return {"store_id": "test-shop", "order_id": "c_" + "a" * 32, "status": "PAID", "is_sandbox": True}


def settings():
    return SimpleNamespace(gateway_cispay_api_key="cis_sec_fake", gateway_cispay_shop_id="test-shop", gateway_test=True)


def test_raw_body_signature_and_sanitized_hint():
    raw, signature = signed({**payload(), "customer_id": "private", "amount": 123})
    assert cis_hint(settings(), raw, signature) == {"order_id": "c_" + "a" * 32, "status": "PAID", "is_test": True}
    with pytest.raises(GatewayError):
        cis_hint(settings(), raw + b" ", signature)


@pytest.mark.parametrize("field,value", [("store_id", "other"), ("order_id", "https://example.com"),
    ("status", "COMPLETED"), ("is_sandbox", False), ("is_sandbox", 1)])
def test_signed_but_wrong_shop_environment_or_order_is_rejected(field, value):
    raw, signature = signed({**payload(), field: value})
    with pytest.raises(GatewayError):
        cis_hint(settings(), raw, signature)
