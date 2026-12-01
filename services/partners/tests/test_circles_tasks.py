import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_circles import context, tap

from gramly_partners import circles_tasks
from gramly_partners.circles_models import Customer, Task, TaskChannel, TaskChannelClaim, TaskClaim
from gramly_partners.models import InboxEvent, utcnow
from gramly_partners.telegram import TelegramError


def test_channel_links_do_not_fetch_arbitrary_urls():
    assert circles_tasks.channel_reference("@example") == ("@example", "https://t.me/example")
    assert circles_tasks.channel_reference("https://t.me/example/") == ("@example", "https://t.me/example")
    assert circles_tasks.channel_reference("https://t.me/+invite", -100123)[0] == -100123
    for value, channel in [("https://t.me/+invite", None), ("https://evil.test/example", None),
                           ("https://t.me/example?x=1", None), ("https://t.me/c/123/1", None),
                           ("https://t.me/+invite", True), ("https://t.me/+invite", 123)]:
        with pytest.raises(ValueError):
            circles_tasks.channel_reference(value, channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [("administrator", "ready"), ("member", "not_admin"), ("left", "not_admin")])
async def test_channel_inspection_requires_current_bot_admin(status, expected):
    calls = []

    async def call(token, method, payload):
        calls.append((method, payload))
        return {"id": -10012, "type": "channel", "title": "Example"} if method == "getChat" else {"status": status}

    result = await circles_tasks.inspect_channel(SimpleNamespace(call=call),
        SimpleNamespace(interface_bot_token="123:fake", interface_bot_id=123), "@example")
    assert result["channel_id"] == -10012 and result["channel_check_status"] == expected
    assert calls[-1] == ("getChatMember", {"chat_id": -10012, "user_id": 123})


@pytest.mark.asyncio
async def test_inspection_failure_is_unknown_and_private_id_must_match():
    async def failed(*args):
        raise TelegramError("telegram_transport")

    settings = SimpleNamespace(interface_bot_token="123:fake", interface_bot_id=123)
    result = await circles_tasks.inspect_channel(SimpleNamespace(call=failed), settings, "@example")
    assert result["channel_check_status"] == "unavailable" and result["channel_id"] is None

    async def wrong(*args):
        return {"id": -10044, "type": "channel"}

    with pytest.raises(ValueError, match="разным"):
        await circles_tasks.inspect_channel(SimpleNamespace(call=wrong), settings, "https://t.me/+invite", -10012)


async def setup(app):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_tasks_enabled = settings.circles_trial_enabled = True
    await tap(sessions, settings, keys, 501)
    async with sessions() as session, session.begin():
        task = Task(title="Channel", kind="channel", target=1, reward_kind="views", reward=3, published=True,
            is_test=settings.payment_environment == "test", channel_id=-10012, channel_url="https://t.me/example",
            channel_bot_id=settings.interface_bot_id, channel_check_status="ready")
        session.add(task)
        await session.flush()
        identifier = task.id
    return sessions, settings, keys, identifier


@pytest.mark.asyncio
async def test_queue_and_telegram_preflight_release_database_connection(app):
    sessions, settings, keys, task_id = await setup(app)
    await tap(sessions, settings, keys, 501, f"claim:{task_id}")
    async with sessions() as session:
        operation = await session.scalar(select(InboxEvent).where(InboxEvent.source_key.startswith(circles_tasks.SOURCE)))
        identifier = operation.id
    methods = []

    async def call(token, method, payload):
        assert sessions.kw["bind"].sync_engine.pool.checkedout() == 0
        methods.append(method)
        return {"status": "administrator" if payload["user_id"] == settings.interface_bot_id else "member"}

    probe = await circles_tasks.tasks_operation_preflight(sessions, settings, SimpleNamespace(call=call), keys, identifier, None)
    assert probe == {"task_check": "subscribed"} and methods == ["getChatMember", "getChatMember"]
    async with sessions() as session, session.begin():
        row = await session.get(InboxEvent, identifier)
        await circles_tasks.process_task_operation(session, settings, keys, row, json.loads(keys.decrypt(row.payload_ciphertext)), probe)
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert user.views == 3 and user.trial_remaining == 1
        assert await session.scalar(select(func.count()).select_from(TaskChannelClaim)) == 1
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 1


@pytest.mark.asyncio
async def test_same_channel_cannot_reward_twice_across_tasks_or_retries(app):
    sessions, settings, keys, task_id = await setup(app)
    async with sessions() as session, session.begin():
        first = await session.get(Task, task_id)
        second = Task(title="Again", kind="channel", target=1, reward_kind="views", reward=5, published=True,
            is_test=first.is_test, channel_id=first.channel_id, channel_url=first.channel_url,
            channel_bot_id=settings.interface_bot_id, channel_check_status="ready")
        session.add(second)
        await session.flush()
        user = await session.scalar(select(Customer))
        ids = user.id, second.id

    async def finish(which):
        async with sessions() as session, session.begin():
            payload = {"customer_id": ids[0], "task_id": which, "task_revision": 1,
                "channel_id": -10012, "interface_bot_id": settings.interface_bot_id}
            row = SimpleNamespace(id=which, source_key=circles_tasks.SOURCE + "test", interface_bot_id=settings.interface_bot_id)
            await circles_tasks.process_task_operation(session, settings, keys, row, payload, {"task_check": "subscribed"})

    await asyncio.gather(finish(task_id), finish(ids[1]))
    await finish(task_id)
    async with sessions() as session:
        user = await session.get(Customer, ids[0])
        assert user.views in {3, 5}
        claim = (await session.scalars(select(TaskChannelClaim))).one()
        assert claim.reward == user.views
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("result,disable,revision", [("not_subscribed", False, 1), ("unavailable", False, 1),
    ("subscribed", True, 1), ("subscribed", False, 2)])
async def test_unavailable_membership_disabled_or_changed_task_never_grants(app, result, disable, revision):
    sessions, settings, keys, task_id = await setup(app)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        task = await session.get(Task, task_id)
        task.published, task.revision = not disable, revision
        payload = {"customer_id": user.id, "task_id": task_id, "task_revision": 1,
            "channel_id": -10012, "interface_bot_id": settings.interface_bot_id}
        row = SimpleNamespace(id=10, source_key=circles_tasks.SOURCE + "test", interface_bot_id=settings.interface_bot_id)
        await circles_tasks.process_task_operation(session, settings, keys, row, payload, {"task_check": result})
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 0
        assert await session.scalar(select(func.count()).select_from(TaskChannelClaim)) == 0


@pytest.mark.asyncio
async def test_channel_admin_revocation_and_out_of_order_updates(app):
    sessions, settings, keys, task_id = await setup(app)
    at = utcnow().replace(microsecond=0)

    async def changed(status, when):
        payload = {"my_chat_member": {"date": int(when.timestamp()), "chat": {"id": -10012, "type": "channel", "title": "Example"},
            "new_chat_member": {"user": {"id": settings.interface_bot_id}, "status": status}}}
        async with sessions() as session, session.begin():
            event = SimpleNamespace(interface_bot_id=settings.interface_bot_id, created_at=when)
            assert await circles_tasks.process_channel_update(session, settings, keys, event, payload)

    await changed("administrator", at)
    await changed("left", at + timedelta(seconds=2))
    await changed("administrator", at + timedelta(seconds=1))
    async with sessions() as session:
        assert (await session.get(Task, task_id)).channel_check_status == "not_admin"
        channel = (await session.scalars(select(TaskChannel))).one()
        assert not channel.admin_ready


@pytest.mark.asyncio
async def test_admin_task_checks_drafts_enable_disable_and_channel_immutability(app, client, monkeypatch):
    from gramly_partners import circles_admin
    from gramly_partners.auth import resource_permission
    app.include_router(circles_admin.router)
    sessions, settings, _ = context(app)
    headers = {"X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret, "X-Authentik-Username": "operator",
        "X-Authentik-Groups": "gramly-owners", "X-Gramly-Admin-Request": "1", "Origin": settings.admin_origin}
    ready = [False]

    async def probe(request, body):
        return {"channel_id": body.channel_id or -10012, "channel_url": body.channel_url,
            "title": "Example", "username": "example", "channel_bot_id": settings.interface_bot_id,
            "channel_check_status": "ready" if ready[0] else "not_admin", "channel_checked_at": utcnow().isoformat()}

    monkeypatch.setattr(circles_admin, "probe_task_channel", probe)
    base = "/api/admin/v1/partners/circles"
    fields = {"title": "Channel", "kind": "channel", "channel_url": "https://t.me/example", "reward": 3,
              "is_test": settings.payment_environment == "test", "published": True}
    checked = await client.post(base + "/tasks/check-channel", headers=headers, json=fields)
    assert checked.status_code == 200 and checked.json()["channel_check_status"] == "not_admin"
    response = await client.post(base + "/tasks", headers={**headers, "Idempotency-Key": "task-create-01"}, json=fields)
    assert response.status_code == 422
    ready[0] = True
    response = await client.post(base + "/tasks", headers={**headers, "Idempotency-Key": "task-create-01"}, json=fields)
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["channel_id"] == -10012 and task["first_published_at"]
    detail = await client.get(base + f'/tasks/{task["id"]}?is_test=true', headers=headers)
    assert detail.status_code == 200 and detail.json()["channel_url"] == fields["channel_url"]
    assert (await client.get(base + f'/tasks/{task["id"]}/claims?is_test=true')).status_code == 403
    claims = await client.get(base + f'/tasks/{task["id"]}/claims?is_test=true', headers=headers)
    assert claims.status_code == 200 and claims.json()["items"] == []
    disabled = await client.put(base + f'/tasks/{task["id"]}', headers={**headers, "Idempotency-Key": "task-disable-01"},
        json={**fields, "published": False, "channel_id": task["channel_id"]})
    assert disabled.status_code == 200 and disabled.json()["published"] is False
    changed = await client.put(base + f'/tasks/{task["id"]}', headers={**headers, "Idempotency-Key": "task-change-01"},
        json={**fields, "channel_id": -10099})
    assert changed.status_code == 409
    listing = await client.get(base + "/tasks?kind=channel&is_test=true", headers=headers)
    assert listing.status_code == 200 and listing.json()["items"][0]["completed"] == 0
    assert resource_permission("circles/tasks/1/claims", "GET") == "analytics.view"
    assert resource_permission("circles/tasks/check-channel", "POST") == "content.edit"
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
