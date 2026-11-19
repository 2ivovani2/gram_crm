import asyncio
import json

import pytest
from sqlalchemy import func, select
from test_circles import catalog, context, tap
from test_team import admin_headers

from gramly_partners import auth
from gramly_partners.auth import AdminIdentity
from gramly_partners.circles_admin import router
from gramly_partners.circles_models import Customer, Order, Pack
from gramly_partners.models import AdminAudit, Outbox

pytestmark = pytest.mark.asyncio
ROOT = "/api/admin/v1/partners/circles/customers"


async def setup(app):
    app.include_router(router)
    sessions, settings, keys = context(app)
    settings.telegram_test_environment = True
    _, _, pack, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        return sessions, settings, keys, user.id, pack


async def test_manual_grant_is_atomic_idempotent_and_has_a_separate_receipt(app, client):
    sessions, _, keys, user, pack = await setup(app)
    path = f"{ROOT}/{user}/grants"
    body = {"is_test": True, "pack_id": pack, "expected_units": 10, "reason": "СБП подтверждена"}
    headers = admin_headers("grant-views-0001")
    first, replay = await asyncio.gather(*(client.post(path, json=body, headers=headers) for _ in range(2)))
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    result = first.json()
    assert (result["units"], result["balance"], result["notification_status"]) == (10, 10, "pending")
    assert (await client.post(path, json={**body, "reason": "Другой платёж"}, headers=headers)).status_code == 409
    async with sessions() as session:
        user_row = await session.get(Customer, user)
        assert user_row.views == 10
        notification = await session.get(Outbox, result["notification_id"])
        payload = json.loads(keys.decrypt(notification.payload_ciphertext))
        assert "начислено 10 просмотров" in payload["text"]
        assert "_circles_screen" not in payload and not notification.circles_notice
        assert all(button.get("icon_custom_emoji_id") for row in payload["reply_markup"]["inline_keyboard"] for button in row)
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        audit = (await session.scalars(select(AdminAudit))).one()
        assert audit.actor == "operator" and "СБП подтверждена" in audit.reason
        assert audit.resource == f"circles_customer:test:{user}"
    history = await client.get(path + "?is_test=true", headers=headers)
    assert history.status_code == 200 and len(history.json()["items"]) == 1
    assert history.json()["items"][0]["balance"] == 10


async def test_manual_grants_serialize_and_blocked_recipient_keeps_balance_without_message(app, client):
    sessions, _, _, user, _ = await setup(app)
    path = f"{ROOT}/{user}/grants"
    async with sessions() as session, session.begin():
        row = await session.get(Customer, user)
        row.delivery_blocked, row.opted_in = True, False
    responses = await asyncio.gather(*(client.post(path,
        json={"is_test": True, "units": units, "reason": "Подтверждённая оплата СБП"},
        headers=admin_headers(f"grant-manual-{units}")) for units in (20, 30)))
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["notification_status"] == "blocked" and response.json()["notification_id"] is None for response in responses)
    async with sessions() as session:
        assert (await session.get(Customer, user)).views == 50
        assert await session.scalar(select(func.count()).select_from(AdminAudit)) == 2


@pytest.mark.parametrize("values", [{"units": 0}, {"units": -1}, {"units": 1.5}, {"units": True},
                                    {"units": 1000001}, {}, {"units": 10, "pack_id": 1}, {"pack_id": "1"}])
async def test_manual_grant_rejects_invalid_quantity(app, client, values):
    sessions, _, _, user, _ = await setup(app)
    response = await client.post(f"{ROOT}/{user}/grants", json={"is_test": True, "reason": "СБП", **values}, headers=admin_headers())
    assert response.status_code == 422
    async with sessions() as session:
        assert (await session.get(Customer, user)).views == 0
        assert await session.scalar(select(func.count()).select_from(AdminAudit)) == 0


async def test_manual_grant_rechecks_pack_environment_permissions_and_notification_status(app, client, monkeypatch):
    sessions, settings, _, user, pack = await setup(app)
    path = f"{ROOT}/{user}/grants"
    body = {"is_test": True, "pack_id": pack, "expected_units": 10, "reason": "СБП подтверждена"}
    headers = admin_headers()
    assert (await client.post(path, json=body)).status_code == 403
    assert (await client.post(path, json=body, headers={**headers, "Origin": "https://bad.test"})).status_code == 403
    assert (await client.post(path, json={**body, "is_test": False}, headers=headers)).status_code == 409
    settings.telegram_test_environment = False
    assert (await client.post(path, json=body, headers=headers)).status_code == 409
    settings.telegram_test_environment = True
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack)).published = False
    assert (await client.post(path, json=body, headers=headers)).status_code == 409
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack)).published = True
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack)).units = 11
    assert (await client.post(path, json=body, headers=headers)).status_code == 409
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack)).units = 10
    response = await client.post(path, json=body, headers=headers)
    assert response.status_code == 200
    async with sessions() as session, session.begin():
        (await session.get(Outbox, response.json()["notification_id"])).status = "unknown"
    assert (await client.get(path + "?is_test=true", headers=headers)).json()["items"][0]["notification_status"] == "unknown"

    async def reader(*args):
        return AdminIdentity("reader", permissions=frozenset({"analytics.view"}))
    monkeypatch.setattr(auth, "sso_identity", reader)
    assert (await client.post(path, json=body, headers=headers)).status_code == 403
    assert (await client.get(path + "?is_test=true", headers=headers)).status_code == 200
