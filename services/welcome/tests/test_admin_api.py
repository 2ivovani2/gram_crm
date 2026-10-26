from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from gramly_welcome.admin_api import (
    BotTransferInput,
    SubscriptionActionInput,
    _payment_filters,
    _payment_row,
    _subscription_is_business,
)
from gramly_welcome.config import Settings, get_settings
from gramly_welcome.db import session_dependency
from gramly_welcome.main import app
from gramly_welcome.models import Owner, Payment, Plan, Subscription


class FakeSession:
    async def scalar(self, _statement: object) -> int:
        return 0

    async def scalars(self, _statement: object) -> FakeScalarResult:
        return FakeScalarResult()


class FakeScalarResult:
    def all(self) -> list[object]:
        return []


@pytest.fixture
def client() -> Iterator[TestClient]:
    async def session_override() -> AsyncIterator[FakeSession]:
        yield FakeSession()

    app.dependency_overrides[session_dependency] = session_override
    app.dependency_overrides[get_settings] = lambda: Settings(
        interface_bot_username="GramlyHelloBot",
        interface_bot_token="telegram-secret",
        crypto_pay_api_token="crypto-secret",
        crypto_pay_webhook_secret="path-secret",
        crypto_pay_api_base_url="https://pay.crypt.bot",
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_public_config_exposes_only_safe_interface_name(client: TestClient) -> None:
    response = client.get("/api/v1/public-config")

    assert response.status_code == 200
    assert response.json() == {"interface_bot_username": "GramlyHelloBot"}


def test_admin_api_rejects_request_without_forward_auth(client: TestClient) -> None:
    response = client.get("/api/admin/v1/overview")

    assert response.status_code == 403
    assert client.get("/api/admin/v1/bots/25/transfer-preview").status_code == 403


def test_admin_api_rejects_non_owner_group_before_database_access(client: TestClient) -> None:
    response = client.get(
        "/api/admin/v1/overview",
        headers={
            "X-authentik-username": "employee",
            "X-authentik-groups": "business|crm-users",
        },
    )

    assert response.status_code == 403


def test_view_account_credentials_require_elevated_group_and_mutation_header(client: TestClient) -> None:
    ordinary = {"X-authentik-username": "editor", "X-authentik-groups": "gramly-hello-admin"}
    assert client.get("/api/admin/v1/view/accounts").status_code == 403
    assert client.post(
        "/api/admin/v1/view/accounts",
        headers={**ordinary, "X-Gramly-Admin-Request": "1"},
        files={"file": ("account.session", b"invalid", "application/octet-stream")},
    ).status_code == 403
    elevated = {"X-authentik-username": "operator", "X-authentik-groups": "gramly-owners"}
    assert client.post(
        "/api/admin/v1/view/accounts",
        headers=elevated,
        files={"file": ("account.session", b"invalid", "application/octet-stream")},
    ).status_code == 403
    assert client.post(
        "/api/admin/v1/view/alert-recipients",
        headers={**ordinary, "X-Gramly-Admin-Request": "1"},
        json={"username": "recipient"},
    ).status_code == 403
    assert client.delete(
        "/api/admin/v1/view/alert-recipients/1",
        headers=elevated,
    ).status_code == 403


@pytest.mark.parametrize("group", sorted({"gramly-owners", "authentik Admins", "Business", "Product", "gramly-hello-admin"}))
def test_view_account_status_is_visible_to_all_admins(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, group: str,
) -> None:
    from gramly_welcome import admin_api

    async def count() -> int:
        return 3

    async def available() -> bool:
        return True

    async def execute(self: FakeSession, statement: object) -> FakeScalarResult:
        return FakeScalarResult()

    async def get(self: FakeSession, model: object, key: object) -> None:
        return None

    monkeypatch.setattr(admin_api, "healthy_count", count)
    monkeypatch.setattr(admin_api, "analytics_available", available)
    monkeypatch.setattr(FakeSession, "execute", execute, raising=False)
    monkeypatch.setattr(FakeSession, "get", get, raising=False)
    response = client.get("/api/admin/v1/view/accounts", headers={
        "X-authentik-username": "editor", "X-authentik-groups": group,
    })
    assert response.status_code == 200
    assert response.json()["healthy"] == 3
    assert response.json()["can_manage"] == (group in admin_api.VIEW_OPERATOR_GROUPS)
    assert "encrypted_session" not in response.text


@pytest.mark.parametrize("group", ["gramly-owners", "authentik Admins", "Business", "Product", "gramly-hello-admin"])
def test_admin_api_accepts_configured_control_group(
    client: TestClient, group: str
) -> None:
    response = client.get(
        "/api/admin/v1/overview",
        headers={
            "X-authentik-username": "control-user",
            "X-authentik-groups": group,
        },
    )

    assert response.status_code == 200


def test_admin_mutation_requires_explicit_same_origin_confirmation(client: TestClient) -> None:
    response = client.post(
        "/api/admin/v1/manuals",
        headers={
            "X-authentik-username": "owner",
            "X-authentik-groups": "gramly-owners",
        },
        json={
            "slug": "welcome-basics",
            "title": "Welcome basics",
            "telegraph_url": "https://telegra.ph/welcome-basics",
        },
    )

    assert response.status_code == 403


def test_payment_readiness_exposes_status_but_not_secret_values(client: TestClient) -> None:
    response = client.get(
        "/api/admin/v1/payments/readiness",
        headers={
            "X-authentik-username": "owner",
            "X-authentik-groups": "gramly-owners",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["crypto_pay"] == {
        "api_token_configured": True,
        "webhook_secret_configured": True,
        "production_api": True,
    }
    assert payload["telegram_stars"] == {"interface_bot_configured": True}
    serialized = response.text
    assert "crypto-secret" not in serialized
    assert "path-secret" not in serialized
    assert "telegram-secret" not in serialized


def test_invoice_filter_rejects_unknown_provider_and_status() -> None:
    with pytest.raises(Exception) as invalid_status:
        _payment_filters(
            q="",
            payment_status="deleted",
            provider="all",
            plan="all",
            created_from=None,
            created_to=None,
        )
    with pytest.raises(Exception) as invalid_provider:
        _payment_filters(
            q="",
            payment_status="all",
            provider="cash",
            plan="all",
            created_from=None,
            created_to=None,
        )

    assert getattr(invalid_status.value, "status_code", None) == 422
    assert getattr(invalid_provider.value, "status_code", None) == 422


def test_settled_invoice_filter_includes_paid_and_refunded() -> None:
    from sqlalchemy.dialects import postgresql

    filters = _payment_filters(
        q="", payment_status="settled", provider="all", plan="all",
        created_from=None, created_to=None,
    )
    assert len(filters) == 1
    sql = str(filters[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
    assert "'paid'" in sql and "'refunded'" in sql


def test_owner_segment_rejects_unknown_value(client: TestClient) -> None:
    response = client.get(
        "/api/admin/v1/owners?segment=unknown",
        headers={"X-authentik-username": "owner", "X-authentik-groups": "gramly-owners"},
    )
    assert response.status_code == 400


def test_invoice_row_exposes_operations_data_without_provider_payload() -> None:
    now = datetime.now(UTC)
    owner = Owner(
        id=7,
        telegram_id=123456,
        username="client",
        first_name="Gramly",
        last_name="Owner",
    )
    plan = Plan(
        id=2,
        slug="business",
        display_name="Business",
        entitlements={},
        max_bots=15,
        max_channels=150,
        monthly_delivery_operations=250_000,
        media_storage_bytes=25 * 1024**3,
    )
    payment = Payment(
        id=42,
        owner_id=owner.id,
        plan_id=plan.id,
        provider="crypto_pay",
        provider_invoice_id="provider-42",
        status="paid",
        amount_rub=Decimal("500.00"),
        provider_payload={"secret_comment": "must-not-leak"},
        created_at=now,
        paid_at=now,
    )

    payload = _payment_row(payment, owner, plan)

    assert payload["owner"] == {
        "id": 7,
        "telegram_id": 123456,
        "username": "client",
        "name": "Gramly Owner",
    }
    assert payload["status"] == "paid"
    assert "provider_payload" not in payload


def test_subscription_admin_action_rejects_short_reason_and_unknown_action() -> None:
    with pytest.raises(ValueError):
        SubscriptionActionInput(action="grant_business", days=30, reason="gift")
    with pytest.raises(ValueError):
        SubscriptionActionInput(action="delete_history", days=30, reason="Requested by owner")


def test_bot_transfer_requires_a_target_and_audit_reason() -> None:
    assert BotTransferInput(target_owner_id=42, reason="Requested by the product owner").target_owner_id == 42
    with pytest.raises(ValueError):
        BotTransferInput(target_owner_id=0, reason="Requested by the product owner")
    with pytest.raises(ValueError):
        BotTransferInput(target_owner_id=42, reason="move")


def test_business_access_summary_requires_active_unexpired_business() -> None:
    now = datetime.now(UTC)
    plan = Plan(
        id=2,
        slug="business",
        display_name="Business",
        entitlements={},
        max_bots=15,
        max_channels=150,
        monthly_delivery_operations=250_000,
        media_storage_bytes=25 * 1024**3,
    )
    subscription = Subscription(
        owner_id=1,
        plan_id=2,
        source="manual",
        status="active",
        starts_at=now,
        ends_at=now + timedelta(days=30),
    )
    assert _subscription_is_business(subscription, plan)
    subscription.ends_at = now - timedelta(seconds=1)
    assert not _subscription_is_business(subscription, plan)
    subscription.ends_at = now + timedelta(days=30)
    subscription.status = "canceled"
    assert not _subscription_is_business(subscription, plan)


def test_wallet_adjustment_requires_elevated_role_confirmation_and_request_header(client: TestClient) -> None:
    import uuid
    body = {"amount": "3.00", "expected_balance": "0.00", "reason": "Correction", "idempotency_key": str(uuid.uuid4()), "confirmed": True}
    path = "/api/admin/v1/owners/1/wallet/adjust"
    assert client.post(path, json=body).status_code == 403
    ordinary = {"X-authentik-username": "editor", "X-authentik-groups": "gramly-hello-admin", "X-Gramly-Admin-Request": "1"}
    assert client.post(path, json=body, headers=ordinary).status_code == 403
    elevated = {**ordinary, "X-authentik-groups": "gramly-owners"}
    assert client.post(path, json={**body, "confirmed": False}, headers=elevated).status_code == 422
    elevated.pop("X-Gramly-Admin-Request")
    assert client.post(path, json=body, headers=elevated).status_code == 403
