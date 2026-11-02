import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from gramly_partners.models import AdminAudit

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


async def test_employee_only_session_permissions_and_immediate_revocation(app, client):
    body = {"permissions": ["content.view"], "active": True, "revision": 0, "reason": "Grant viewer"}
    response = await client.put("/api/admin/v1/partners/members/303", json=body, headers=admin_headers())
    assert response.status_code == 200, response.text
    login = await client.post("/api/v1/session/telegram", json={"init_data": init_data(app.state.settings.interface_bot_token,303)},
                               headers={"Origin": "https://partners.gramly.tech"})
    assert login.status_code == 200
    assert login.json()["owner_allowed"] is False
    assert login.json()["permissions"] == ["content.view"]
    assert (await client.get("/api/v1/dashboard")).status_code == 403
    assert (await client.get("/api/v1/team/catalog")).status_code == 200
    assert (await client.get("/api/v1/team/bots")).status_code == 200
    assert (await client.get("/api/v1/team/sales")).status_code == 403
    assert (await client.get("/api/v1/team/members")).status_code == 403
    mutation = await client.post("/api/v1/team/catalog", json={"title": "Unauthorized"})
    assert mutation.status_code == 403
    mutation = await client.post("/api/v1/team/bots/1/actions", json={"action": "pause", "revision": 1},
        headers={"Origin": "https://partners.gramly.tech", "X-CSRF-Token": login.json()["csrf_token"],
                 "Idempotency-Key": "viewer-cannot-control-bot"})
    assert mutation.status_code == 403
    await client.put("/api/admin/v1/partners/members/303", json={**body, "active": False,"revision":1},
                     headers=admin_headers("team-revoke-0002"))
    assert (await client.get("/api/v1/team/catalog")).status_code == 403


async def test_sso_group_is_not_a_grant_and_root_cannot_be_replaced(app, client):
    headers = admin_headers()
    headers["X-authentik-username"] = "unmapped"
    assert (await client.get("/api/admin/v1/partners/session", headers=headers)).status_code == 403
    body={"permissions": [], "active": False,"revision":0,"reason":"Try removing root"}
    assert (await client.put("/api/admin/v1/partners/members/101",json=body,headers=admin_headers())).status_code == 403
    body.update(sso_username="operator",permissions=["access.manage"])
    assert (await client.put("/api/admin/v1/partners/members/303",json=body,headers=admin_headers())).status_code == 409
    data=(await client.get("/api/admin/v1/partners/members",headers=admin_headers())).json()
    assert data["items"][0]["is_super_admin"] is True


async def test_member_revision_idempotency_and_audit(app, client):
    body={"permissions":["pricing.manage"],"revision":0,"reason":"Grant pricing"}
    first=await client.put("/api/admin/v1/partners/members/303",json=body,headers=admin_headers())
    repeat=await client.put("/api/admin/v1/partners/members/303",json=body,headers=admin_headers())
    assert first.status_code==200 and repeat.json()==first.json()
    assert (await client.put("/api/admin/v1/partners/members/303",json=body,
                            headers=admin_headers("different-key-0002"))).status_code==409
    async with app.state.sessions() as session:
        rows=list(await session.scalars(select(AdminAudit).where(AdminAudit.resource=="member:303")))
        assert len(rows)==1 and rows[0].actor=="operator"


async def test_telegram_staff_mutations_require_csrf_and_origin(app, client):
    login=await client.post("/api/v1/session/telegram",json={"init_data":init_data(app.state.settings.interface_bot_token,101)},
                             headers={"Origin":"https://partners.gramly.tech"})
    csrf=login.json()["csrf_token"]
    body={"permissions":["content.view"],"revision":0,"reason":"Grant viewer"}
    path="/api/v1/team/members/303"
    assert (await client.put(path,json=body,headers={"Idempotency-Key":"csrf-case-0001"})).status_code==403
    headers={"Idempotency-Key":"csrf-case-0002","X-CSRF-Token":csrf,"Origin":"https://evil.invalid"}
    assert (await client.put(path,json=body,headers=headers)).status_code==403
    headers.update(Origin="https://partners.gramly.tech")
    result=await client.put(path,json=body,headers=headers)
    assert result.status_code==200,result.text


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
