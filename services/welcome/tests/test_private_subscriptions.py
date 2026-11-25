from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_private_billing_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path(__file__).resolve().parents[3] / "ops/welcome/private_subscription_smoke.py"
    spec = importlib.util.spec_from_file_location("private_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from sqlalchemy import event
    from sqlalchemy.engine import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from gramly_welcome import owner_reply

    create_engine = module.create_async_engine

    def engine_with_slow_cleanup(*args: Any, **kwargs: Any) -> AsyncEngine:
        engine: AsyncEngine = create_engine(*args, **kwargs)

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def slow_cleanup(connection: Connection, cursor: Any, statement: str, parameters: Any,
                         context: Any, executemany: bool) -> None:
            if statement.startswith('DROP SCHEMA IF EXISTS "private_smoke_'):
                cursor.execute("SELECT pg_sleep(2.1)")

        return engine

    monkeypatch.setattr(module, "create_async_engine", engine_with_slow_cleanup)

    def global_pool_forbidden() -> None:
        raise AssertionError("Smoke test escaped its isolated PostgreSQL schema")

    monkeypatch.setattr(owner_reply, "owner_engine", global_pool_forbidden)
    result = await module.check()
    assert result["external_provider_calls"] == 0


def test_checkout_period_validation_and_rounding() -> None:
    from decimal import Decimal

    from pydantic import ValidationError

    from gramly_welcome.app_api import CheckoutRequest
    from gramly_welcome.billing_offers import business_quote
    from gramly_welcome.models import Plan
    assert CheckoutRequest().months == 1
    with pytest.raises(ValidationError):
        CheckoutRequest.model_validate({"months": 2})
    quote = business_quote(Plan(price_rub=Decimal("10.01"), price_xtr=5, referral_base_rub=Decimal("10.01")), 6)
    assert quote["rub"] == "54.05" and quote["xtr"] == 27
    assert business_quote(Plan(price_xtr=10), 3)["xtr"] == 29
    assert business_quote(Plan(price_rub=Decimal("10.01")), 3)["referral_base_rub"] == "28.53"


def test_invalid_provider_numbers_are_unavailable() -> None:
    from gramly_welcome.crypto_pay import CryptoPayError, parse_invoice
    for amount in ["NaN", "Infinity", "0", "bad"]:
        with pytest.raises(CryptoPayError):
            parse_invoice({"invoice_id": 1, "amount": amount})
