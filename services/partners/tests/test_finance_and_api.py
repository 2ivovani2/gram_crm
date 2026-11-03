import asyncio
import hashlib
import hmac
import json
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from gramly_partners.auth import verify_init_data
from gramly_partners.config import Settings
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import (
    AdminAudit,
    InboxEvent,
    LedgerEntry,
    ManagedBot,
    Program,
    ProgramAssignment,
    Sale,
    StartEvent,
)
from gramly_partners.services import cents, dashboard, split_sale


def signed_data(token="123456:test-only", telegram_id=101, **changes):
    values = {"auth_date": str(int(time.time())),
              "user": json.dumps({"id": telegram_id, "first_name": "Owner", "username": "owner"})}
    values.update(changes)
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(key, "\n".join(f"{k}={values[k]}" for k in sorted(values)).encode(),
                              hashlib.sha256).hexdigest()
    return urlencode(values)


async def login(client, telegram_id=101):
    response = await client.post("/api/v1/session/telegram", json={"init_data": signed_data(telegram_id=telegram_id)},
                                 headers={"Origin": "https://partners.gramly.tech"})
    assert response.status_code == 200, response.text
    return {"Origin": "https://partners.gramly.tech", "X-CSRF-Token": response.json()["csrf_token"]}


def admin(key="test-request-0001", **extra):
    return {"X-authentik-username": "operator", "X-authentik-groups": "gramly-hello-admin",
            "X-Gramly-Partners-Admin-Secret": "test-admin-proxy-secret-only-00000001",
            "Origin": "https://hello-admin.gramly.tech", "X-Gramly-Admin-Request": "1",
            "Idempotency-Key": key, **extra}


async def bot(app, owner_id=1, telegram_id=1001):
    async with app.state.sessions() as session:
        row = ManagedBot(owner_id=owner_id, telegram_id=telegram_id, program_id=1,
                         title="<channel & name>", username="test_bot", status="active")
        session.add(row)
        await session.flush()
        session.add(ProgramAssignment(bot_id=row.id, program_id=1))
        await session.commit()
        return row.id


async def sale(client, bot_id, key="sale-request-0001", **changes):
    body = {"bot_id": bot_id, "buyer_telegram_id": 900, "gross_usd": "100.00", "gateway_fee_usd": "4.00"}
    body.update(changes)
    return await client.post("/api/admin/v1/partners/mock/sales", json=body, headers=admin(key))


def test_money_conserves_every_cent_and_rejects_invalid_amounts():
    assert split_sale(10000, 400, 7500) == (7200, 2400)
    assert split_sale(1, 0, 7500) == (1, 0)
    assert split_sale(2, 0, 7500) == (2, 0)  # half-up at 1.5 cents
    for gross in range(1, 300):
        owner, platform = split_sale(gross, gross // 10, 7500)
        assert owner + platform + gross // 10 == gross
    for amount in ("NaN", "Infinity", "1.001"):
        with pytest.raises(HTTPException):
            cents(amount)
    assert cents(Decimal("123.45")) == 12345


def test_telegram_auth_rejects_other_product_replay_and_duplicate_fields():
    assert verify_init_data(signed_data(), "123456:test-only", 300)["id"] == 101
    for value in (signed_data("999999:another-product"), signed_data(auth_date="0"),
                  signed_data() + "&auth_date=123", signed_data(telegram_id=-1)):
        with pytest.raises(HTTPException):
            verify_init_data(value, "123456:test-only", 300)


def test_secrets_never_appear_in_settings_repr():
    settings = Settings(interface_bot_token="private-token", token_encryption_keys="secret-key",
                        s3_secret_access_key="private-s3", admin_proxy_secret="private-admin-proxy")
    assert not any(secret in repr(settings) for secret in (
        "private-token", "secret-key", "private-s3", "private-admin-proxy"))


@pytest.mark.parametrize("public", [False, True])
def test_owner_admission_requires_positive_id_and_public_flag_or_allowlist(public):
    settings = Settings(pilot_owner_ids=[101], public_registration_enabled=public)
    assert all(not settings.owner_allowed(value) for value in (None, 0, -1))
    assert settings.owner_allowed(101)
    assert settings.owner_allowed(303) is public


async def test_owner_sessions_csrf_allowlist_and_cross_tenant_access(client, app):
    mine, foreign = await bot(app), await bot(app, owner_id=2, telegram_id=1002)
    assert (await client.get("/api/v1/bots")).status_code == 401
    headers = await login(client)
    response = await client.get("/api/v1/bots")
    assert [row["id"] for row in response.json()["items"]] == [mine]
    assert not any("token" in key or "secret" in key for key in response.json()["items"][0])
    assert (await client.get(f"/api/v1/dashboard?bot_id={foreign}")).status_code == 404
    assert (await client.post(f"/api/v1/bots/{mine}/actions", json={"action": "pause", "revision": 1},
                              headers={"Idempotency-Key": "pause-no-csrf"})).status_code == 403
    headers["Idempotency-Key"] = "pause-valid-0001"
    response = await client.post(f"/api/v1/bots/{mine}/actions", json={"action": "pause", "revision": 1}, headers=headers)
    assert response.status_code == 200 and response.json()["status"] == "paused"
    headers["Idempotency-Key"] = "pause-stale-0001"
    response = await client.post(f"/api/v1/bots/{mine}/actions", json={"action": "pause", "revision": 1}, headers=headers)
    assert response.status_code == 409
    blocked = await client.post("/api/v1/session/telegram", json={"init_data": signed_data(telegram_id=303)},
                                 headers={"Origin": "https://partners.gramly.tech"})
    assert blocked.status_code == 403


async def test_public_registration_admits_new_owner_without_staff_or_foreign_bot_access(client, app):
    foreign = await bot(app)
    headers = {"Origin": "https://partners.gramly.tech"}
    body = {"init_data": signed_data(telegram_id=303)}
    assert app.state.settings.public_registration_enabled is False
    assert (await client.post("/api/v1/session/telegram", json=body, headers=headers)).status_code == 403
    app.state.settings.public_registration_enabled = True
    invalid = {"init_data": signed_data("another-bot-token", telegram_id=303)}
    assert (await client.post("/api/v1/session/telegram", json=invalid, headers=headers)).status_code == 401
    response = await client.post("/api/v1/session/telegram", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["owner"]["telegram_id"] == 303
    assert response.json()["owner_allowed"] is True
    assert response.json()["permissions"] == [] and response.json()["is_super_admin"] is False
    assert (await client.get("/api/v1/session")).json()["owner_allowed"] is True
    assert (await client.get("/api/v1/programs")).status_code == 200
    assert (await client.get("/api/v1/bots")).json()["items"] == []
    assert (await client.get(f"/api/v1/dashboard?bot_id={foreign}")).status_code == 404
    action = {"action": "pause", "revision": 1}
    mutation = {**headers, "Idempotency-Key": "public-owner-foreign-bot"}
    assert (await client.post(f"/api/v1/bots/{foreign}/actions", json=action, headers=mutation)).status_code == 403
    mutation["X-CSRF-Token"] = response.json()["csrf_token"]
    assert (await client.post(f"/api/v1/bots/{foreign}/actions", json=action, headers=mutation)).status_code == 404
    for path in ("catalog", "members", "payouts"):
        assert (await client.get(f"/api/v1/team/{path}")).status_code == 404
    assert (await client.post(f"/api/v1/team/bots/{foreign}/actions", json=action, headers=mutation)).status_code == 404
    assert (await client.get("/api/admin/v1/partners/summary")).status_code == 403
    assert app.state.settings.stars_enabled is False and app.state.settings.crypto_pay_enabled is False
    app.state.settings.public_registration_enabled = False
    assert (await client.get("/api/v1/session")).status_code == 403
    assert (await client.get("/api/v1/bots")).status_code == 403
    await login(client, 101)
    assert (await client.get("/api/v1/bots")).status_code == 200


async def test_admin_identity_requires_trusted_peer_group_and_origin(client, app):
    assert (await client.get("/api/admin/v1/partners/summary")).status_code == 403
    assert (await client.get("/api/admin/v1/partners/summary", headers=admin())).status_code == 200
    for supplied in ("", "wrong-secret"):
        response = await client.get("/api/admin/v1/partners/summary", headers=admin(**{
            "X-Gramly-Partners-Admin-Secret": supplied}))
        assert response.status_code == 403
    app.state.settings.admin_proxy_secret = ""
    assert (await client.get("/api/admin/v1/partners/summary", headers=admin())).status_code == 403
    app.state.settings.admin_proxy_secret = "test-admin-proxy-secret-only-00000001"
    assert (await client.get("/api/admin/v1/partners/summary", headers=admin(**{
        "X-authentik-groups": "gramly-owners"}))).status_code == 200
    app.state.settings.trusted_proxy_cidrs = []
    assert (await client.get("/api/admin/v1/partners/summary", headers=admin())).status_code == 403
    app.state.settings.trusted_proxy_cidrs = ["127.0.0.1/32"]
    response = await client.post("/api/admin/v1/partners/faq", json={"question": "Q", "answer": "A"},
                                 headers=admin(Origin="https://evil.example"))
    assert response.status_code == 403
    response = await client.post("/api/admin/v1/partners/faq", json={"question": "Q", "answer": "A"},
                                 headers=admin(**{"X-authentik-groups": "not-an-admin"}))
    assert response.status_code == 403


async def test_sale_repeat_is_atomic_and_split_is_snapshotted(client, app):
    bot_id = await bot(app)
    first, replay = await asyncio.gather(sale(client, bot_id), sale(client, bot_id))
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    assert first.json()["owner_income_usd"] == "72.00"
    assert first.json()["platform_income_usd"] == "24.00"
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 1
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 1
        assert await session.scalar(select(func.count(StartEvent.id))) == 1
        assert await session.scalar(select(func.count(AdminAudit.id))) == 1
        row = await session.get(Program, 1)
        row.owner_share_bps = 5000
        await session.commit()
    next_sale = await sale(client, bot_id, key="sale-second-0001")
    assert next_sale.json()["owner_income_usd"] == "48.00"
    assert (await sale(client, bot_id, gross_usd="101.00")).status_code == 409
    async with app.state.sessions() as session:
        assert (await session.get(Sale, first.json()["id"])).owner_share_bps == 7500


async def test_sale_waits_for_lifecycle_lock_and_rechecks_paused_bot(client, app):
    bot_id = await bot(app)
    async with app.state.sessions() as session:
        row = await session.scalar(select(ManagedBot).where(ManagedBot.id == bot_id).with_for_update())
        row.status = "paused"
        await session.flush()
        waiting = asyncio.create_task(sale(client, bot_id, key="sale-pause-race-0001"))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        await session.commit()
    response = await waiting
    assert response.status_code == 409
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 0


async def test_sale_uses_new_program_after_concurrent_assignment_switch(client, app):
    bot_id = await bot(app)
    async with app.state.sessions() as session:
        program = Program(slug="test-second", name="Second program", is_available=True, owner_share_bps=5000)
        session.add(program)
        await session.flush()
        row = await session.scalar(select(ManagedBot).where(ManagedBot.id == bot_id).with_for_update())
        row.program_id = program.id
        await session.flush()
        waiting = asyncio.create_task(sale(client, bot_id, key="sale-switch-race-0001"))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        await session.commit()
    response = await waiting
    assert response.status_code == 200
    assert response.json()["program_name"] == "Second program"
    assert response.json()["owner_income_usd"] == "48.00"


async def test_payout_concurrency_replay_reserve_release_and_immutable_ledger(client, app):
    bot_id = await bot(app)
    assert (await sale(client, bot_id)).status_code == 200
    headers = await login(client)
    payload = {"amount_usd": "60.00"}
    first, second = await asyncio.gather(*[
        client.post("/api/v1/payouts", json=payload, headers={**headers, "Idempotency-Key": key})
        for key in ("payout-one-0001", "payout-two-0001")])
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    successful = first if first.status_code == 200 else second
    assert successful.json()["recipient_telegram_id"] == 101
    request_key = "payout-one-0001" if first.status_code == 200 else "payout-two-0001"
    replay = await client.post("/api/v1/payouts", json=payload,
                                headers={**headers, "Idempotency-Key": request_key})
    assert replay.json() == successful.json()
    dashboard_response = await client.get("/api/v1/dashboard")
    assert dashboard_response.json()["balance"] == {"available_usd": "12.00", "reserved_usd": "60.00", "stars_equivalent_usd": "0.00"}
    payout_id = successful.json()["id"]
    decision = {"action": "reject", "reason": "test rejection"}
    response = await client.post(f"/api/admin/v1/partners/payouts/{payout_id}/actions", json=decision,
                                 headers=admin("reject-payout-0001"))
    assert response.status_code == 200
    assert (await client.get("/api/v1/dashboard")).json()["balance"] == {
        "available_usd": "72.00", "reserved_usd": "0.00", "stars_equivalent_usd": "0.00"}
    async with app.state.sessions() as session:
        with pytest.raises(DBAPIError):
            await session.execute(text("UPDATE partners_ledger_entry SET amount_cents = 0"))
        await session.rollback()
        session.add(LedgerEntry(owner_id=1, kind="commission", amount_cents=1, is_test=False,
                                valuation_kind="actual_usd"))
        await session.commit()
        from gramly_partners.services import balance
        assert (await balance(session, 1, True))["available_usd"] == "72.00"
        assert (await balance(session, 1, False))["available_usd"] == "0.01"


async def test_mock_paid_payout_never_calls_external_provider(client, app):
    bot_id = await bot(app)
    await sale(client, bot_id)
    headers = await login(client)
    response = await client.post("/api/v1/payouts", json={"amount_usd": "12.00"},
                                 headers={**headers, "Idempotency-Key": "mock-payout-0001"})
    payout_id = response.json()["id"]
    response = await client.post(f"/api/admin/v1/partners/payouts/{payout_id}/actions",
                                 json={"action": "approve", "reason": "mock only"}, headers=admin("approve-0001"))
    assert response.status_code == 200 and response.json()["is_test"] is True
    assert response.json()["status"] == "paid"
    assert (await client.get("/api/v1/dashboard")).json()["balance"] == {
        "available_usd": "60.00", "reserved_usd": "0.00", "stars_equivalent_usd": "0.00"}
    replay = await client.post(f"/api/admin/v1/partners/payouts/{payout_id}/actions",
                               json={"action": "approve", "reason": "same outcome"}, headers=admin("approve-0002"))
    assert replay.status_code == 200
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 4


async def test_conversion_counts_per_bot_and_requires_both_events_in_period(client, app):
    first, second = await bot(app), await bot(app, telegram_id=1002)
    for index, bot_id in enumerate((first, first, second)):
        response = await sale(client, bot_id, key=f"cohort-sale-{index}", buyer_telegram_id=900,
                              started_at="2026-10-01T00:00:00+03:00", paid_at="2026-10-02T10:00:00+03:00")
        assert response.status_code == 200
    async with app.state.sessions() as session:
        session.add(StartEvent(bot_id=first, telegram_user_id=901, update_id="nonpayer",
                               occurred_at=datetime(2026, 10, 3, tzinfo=UTC)))
        await session.commit()
    await sale(client, first, key="cross-month-sale-0001", buyer_telegram_id=901,
               started_at="2026-10-03T00:00:00+03:00", paid_at="2026-11-01T00:00:00+03:00")
    await login(client)
    response = await client.get("/api/v1/dashboard?date_from=2026-10-01&date_to=2026-10-31&group=month")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["totals"]["sales_count"] == 3
    assert data["totals"]["started_users"] == 3
    assert data["totals"]["buyers"] == 2
    assert data["totals"]["conversion_percent"] == "66.67"
    assert data["series"][0]["sales_usd"] == data["totals"]["sales_usd"]
    assert data["series"][0]["conversion_percent"] == "66.67"
    async with app.state.sessions() as session:
        result = await dashboard(session, 1, None, date(2026, 9, 1), date(2026, 9, 30), "month")
        assert result["totals"]["conversion_percent"] is None


async def test_detach_queues_encrypted_work_and_retains_history(client, app):
    bot_id = await bot(app)
    await sale(client, bot_id)
    headers = await login(client)
    response = await client.post(f"/api/v1/bots/{bot_id}/actions", json={"action": "detach", "revision": 1},
                                 headers={**headers, "Idempotency-Key": "detach-history-0001"})
    assert response.status_code == 200 and response.json()["status"] == "detaching"
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 1
        event = await session.scalar(select(InboxEvent))
        assert event.source_key == f"operation:{bot_id}" and event.update_id == 2
        keyring = TokenKeyring.parse(app.state.settings.token_encryption_keys)
        assert json.loads(keyring.decrypt(event.payload_ciphertext))["kind"] == "detach"
