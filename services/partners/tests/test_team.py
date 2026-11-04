import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, select

from gramly_partners.auth import PERMISSIONS
from gramly_partners.models import AdminAudit
from gramly_partners.team_models import TeamMember

pytestmark = pytest.mark.asyncio


def init_data(token, actor):
    values = {"auth_date": str(int(time.time())), "user": json.dumps({"id": actor, "first_name": "Staff"})}
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(key, "\n".join(f"{k}={values[k]}" for k in sorted(values)).encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


def admin_headers(key="team-action-0001"):
    return {"X-authentik-username": "operator", "X-authentik-groups": "gramly-hello-admin",
            "X-Gramly-Partners-Admin-Secret": "test-admin-proxy-secret-only-00000001",
            "X-Gramly-Admin-Request": "1", "Origin": "https://hello-admin.gramly.tech", "Idempotency-Key": key}


@pytest.mark.parametrize("legacy", [None, ([], True), (["content.view"], False)])
async def test_any_admitted_sso_admin_has_equal_working_access_without_member_record(app, client, legacy):
    if legacy is not None:
        async with app.state.sessions() as session, session.begin():
            session.add(TeamMember(telegram_id=303, sso_username="viewer", permissions=legacy[0], active=legacy[1]))
    headers = {**admin_headers(), "X-authentik-username": "viewer"}
    response = await client.get("/api/admin/v1/partners/session", headers=headers)
    assert response.status_code == 200, response.text
    assert set(response.json()["permissions"]) == PERMISSIONS
    assert response.json()["telegram_id"] is None and not response.json()["is_super_admin"]
    for resource in ("catalog", "bots", "sales", "settings"):
        assert (await client.get(f"/api/admin/v1/partners/{resource}", headers=headers)).status_code == 200
    assert (await client.post("/api/admin/v1/partners/faq", json={"question": "Q", "answer": "A"},
                              headers=headers)).status_code == 200
    mock = {"bot_id": 1, "buyer_telegram_id": 999, "gross_usd": "1.00", "gateway_fee_usd": "0.00"}
    assert (await client.post("/api/admin/v1/partners/mock/sales", json=mock, headers=headers)).status_code == 403
    async with app.state.sessions() as session:
        members = list(await session.scalars(select(TeamMember)))
        assert len(members) == (0 if legacy is None else 1)
        if legacy is not None:
            assert (members[0].permissions, members[0].active) == legacy


async def test_removed_member_routes_preserve_historical_records_and_audit(app, client):
    async with app.state.sessions() as session, session.begin():
        session.add(TeamMember(telegram_id=303, sso_username="retired", permissions=["content.view"], active=False))
        session.add(AdminAudit(actor="former-admin", action="PUT", resource="member:303", reason="Historical grant"))
    assert (await client.get("/api/admin/v1/partners/members", headers=admin_headers())).status_code == 404
    assert (await client.put("/api/admin/v1/partners/members/303", json={}, headers=admin_headers())).status_code == 404
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(TeamMember.telegram_id))) == 1
        audit = await session.scalar(select(AdminAudit))
        assert audit.actor == "former-admin" and audit.reason == "Historical grant"


@pytest.mark.parametrize("override", [
    {"X-authentik-groups": "untrusted-group"},
    {"X-authentik-username": ""},
    {"X-Gramly-Partners-Admin-Secret": "wrong"},
])
async def test_equal_admin_access_still_requires_verified_sso_boundary(client, override):
    assert (await client.get("/api/admin/v1/partners/session", headers={**admin_headers(), **override})).status_code == 403


async def test_configured_sso_root_does_not_require_telegram_identity(app, client):
    assert app.state.settings.super_admin_telegram_id is None
    response = await client.get("/api/admin/v1/partners/session", headers=admin_headers())
    assert response.status_code == 200 and response.json()["telegram_id"] is None
    assert response.json()["is_super_admin"] is True and set(response.json()["permissions"]) == PERMISSIONS


@pytest.mark.parametrize("group", ["gramly-owners", "authentik Admins"])
async def test_explicit_sso_owner_groups_require_proxy_proof_peer_and_mutation_origin(app, client, group):
    settings = app.state.settings
    settings.super_admin_sso_username = ""
    headers = {**admin_headers(), "X-authentik-username": "first-owner", "X-authentik-groups": group}
    assert settings.super_admin_sso_groups == []
    ordinary = await client.get("/api/admin/v1/partners/session", headers=headers)
    assert ordinary.status_code == 200 and not ordinary.json()["is_super_admin"]
    settings.super_admin_sso_groups = [group]
    response = await client.get("/api/admin/v1/partners/session", headers=headers)
    assert response.status_code == 200 and response.json()["is_super_admin"] is True
    assert response.json()["telegram_id"] is None and set(response.json()["permissions"]) == PERMISSIONS
    assert (await client.get("/api/admin/v1/partners/session", headers={**headers,
        "X-Gramly-Partners-Admin-Secret": "wrong"})).status_code == 403
    settings.trusted_proxy_cidrs = []
    assert (await client.get("/api/admin/v1/partners/session", headers=headers)).status_code == 403
    settings.trusted_proxy_cidrs = ["127.0.0.1/32"]
    assert (await client.post("/api/admin/v1/partners/faq", json={"question": "Q", "answer": "A"},
        headers={**headers, "Origin": "https://evil.invalid"})).status_code == 403
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(TeamMember.telegram_id))) == 0


async def test_legacy_telegram_root_never_grants_owner_or_admin_access(app, client):
    app.state.settings.super_admin_telegram_id = 101
    app.state.settings.pilot_owner_ids = [202]
    body = {"init_data": init_data(app.state.settings.interface_bot_token,101)}
    assert (await client.post("/api/v1/session/telegram", json=body,
                             headers={"Origin":"https://partners.gramly.tech"})).status_code == 403
    app.state.settings.public_registration_enabled = True
    login=await client.post("/api/v1/session/telegram",json={"init_data":init_data(app.state.settings.interface_bot_token,101)},
                             headers={"Origin":"https://partners.gramly.tech"})
    csrf=login.json()["csrf_token"]
    assert login.json()["permissions"] == [] and login.json()["is_super_admin"] is False
    assert (await client.get("/api/v1/team/session")).status_code == 404
    body={"permissions":["content.view"],"revision":0,"reason":"Grant viewer"}
    path="/api/v1/team/members/303"
    assert (await client.put(path,json=body,headers={"Idempotency-Key":"csrf-case-0001"})).status_code==404
    headers={"Idempotency-Key":"csrf-case-0002","X-CSRF-Token":csrf,"Origin":"https://evil.invalid"}
    assert (await client.put(path,json=body,headers=headers)).status_code==404
    headers.update(Origin="https://partners.gramly.tech")
    result=await client.put(path,json=body,headers=headers)
    assert result.status_code==404,result.text
    assert (await client.get("/api/admin/v1/partners/session")).status_code == 403
    app.state.settings.public_registration_enabled = False
    assert (await client.get("/api/v1/session")).status_code == 403


async def test_sso_group_admin_idempotency_scopes_use_username(app, client):
    for actor in ("alice", "bob"):
        headers = {**admin_headers("same-key-two-sso-users"), "X-authentik-username": actor,
                   "X-authentik-groups": "gramly-owners"}
        response = await client.post("/api/admin/v1/partners/faq", json={"question": actor, "answer": "A"}, headers=headers)
        repeated = await client.post("/api/admin/v1/partners/faq", json={"question": actor, "answer": "A"}, headers=headers)
        assert response.status_code == 200 and repeated.json() == response.json()
    async with app.state.sessions() as session:
        rows = list(await session.scalars(select(AdminAudit)))
        assert {row.actor for row in rows} == {"alice", "bob"} and len(rows) == 2


async def test_rate_revision_and_no_guessed_default(client):
    path="/api/admin/v1/partners/settings"
    assert (await client.get(path,headers=admin_headers())).json()["stars_usd_rate"] is None
    body={"stars_usd_rate":"0.013","revision":0,"reason":"Approved accounting rate"}
    response=await client.patch(path,json=body,headers=admin_headers())
    assert response.status_code==200,response.text
    assert response.json()["revision"]==1
    assert (await client.patch(path,json={**body,"revision":0},headers=admin_headers("rate-new-key-0002"))).status_code==409


async def test_allocation_cycle_exposes_readable_bot_title(app, client):
    from gramly_partners.content import activate
    from gramly_partners.models import ManagedBot, ProgramAssignment
    async with app.state.sessions() as session, session.begin():
        bot = ManagedBot(id=1, owner_id=1, telegram_id=777, program_id=1, status="active", title="Название <канала>")
        session.add(bot)
        await session.flush()
        session.add(ProgramAssignment(bot_id=1, program_id=1))
        await session.flush()
        await activate(session, bot)
    response = await client.get("/api/admin/v1/partners/cycles", headers=admin_headers())
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["bot_title"] == "Название <канала>" and row["deficit"] == 15


async def test_live_payout_without_recipient_cannot_be_approved(app, client):
    from gramly_partners.models import PayoutRequest
    async with app.state.sessions() as session, session.begin():
        session.add(PayoutRequest(id=1, owner_id=1, amount_cents=1000, is_test=False))
    response = await client.post("/api/admin/v1/partners/payouts/1/actions",
        json={"action": "approve", "reason": "Check missing recipient"}, headers=admin_headers())
    assert response.status_code == 409
