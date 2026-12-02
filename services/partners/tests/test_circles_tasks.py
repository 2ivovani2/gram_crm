import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_circles import context, tap

from gramly_partners import circles_tasks
from gramly_partners.circles_models import (
    Customer,
    Task,
    TaskChannel,
    TaskChannelClaim,
    TaskClaim,
    TaskJoinRequest,
)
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


async def join_request(sessions, settings, keys, **overrides):
    now = utcnow().replace(microsecond=0)
    payload = {"chat_join_request": {"date": int(now.timestamp()), "chat": {"id": -10012, "type": "channel"},
        "from": {"id": 501}, "user_chat_id": 999999}}
    payload["chat_join_request"].update(overrides.pop("request", {}))
    event = SimpleNamespace(interface_bot_id=settings.interface_bot_id, created_at=now,
        source_key=f"owner:{settings.interface_bot_id}")
    for key, value in overrides.items():
        setattr(event, key, value)
    async with sessions() as session, session.begin():
        assert await circles_tasks.process_channel_update(session, settings, keys, event, payload)
    return now


@pytest.mark.asyncio
async def test_authentic_join_request_grants_before_approval_exactly_once(app):
    sessions, settings, keys, task_id = await setup(app)
    requested_at = await join_request(sessions, settings, keys)
    await join_request(sessions, settings, keys, request={"date": int((requested_at-timedelta(days=1)).timestamp())})
    await tap(sessions, settings, keys, 501, f"claim:{task_id}")
    async with sessions() as session:
        operation = await session.scalar(select(InboxEvent).where(InboxEvent.source_key.startswith(circles_tasks.SOURCE)))
        identifier, payload = operation.id, json.loads(keys.decrypt(operation.payload_ciphertext))
        proof = (await session.scalars(select(TaskJoinRequest))).one()
        assert proof.requested_at == requested_at
        assert proof.customer_id == payload["customer_id"]
        assert proof.interface_bot_id == settings.interface_bot_id
    member_status = ["left"]
    calls = []

    async def call(token, method, data):
        assert sessions.kw["bind"].sync_engine.pool.checkedout() == 0
        calls.append((method, data["user_id"]))
        return {"status": "administrator" if data["user_id"] == settings.interface_bot_id else member_status[0]}

    async def finish(probe):
        async with sessions() as session, session.begin():
            row = await session.get(InboxEvent, identifier)
            await circles_tasks.process_task_operation(session, settings, keys, row, payload, probe)

    probe = await circles_tasks.tasks_operation_preflight(sessions, settings, SimpleNamespace(call=call), keys, identifier, None)
    assert probe == {"task_check": "pending_request"}
    assert calls == [("getChatMember", settings.interface_bot_id), ("getChatMember", 501)]
    await asyncio.gather(finish(probe), finish(probe))
    member_status[0] = "member"
    subscribed = await circles_tasks.tasks_operation_preflight(sessions, settings, SimpleNamespace(call=call), keys, identifier, None)
    assert subscribed == {"task_check": "subscribed"}
    await finish(subscribed)
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert user.views == 3 and user.trial_remaining == 1
        assert await session.scalar(select(func.count()).select_from(TaskChannelClaim)) == 1
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["old_bot", "operation_source", "unknown_user", "wrong_channel", "disabled_task", "wrong_task_bot", "wrong_realm", "invalid_date"])
async def test_join_request_never_creates_proof_outside_current_task_user_scope(app, case):
    sessions, settings, keys, task_id = await setup(app)
    overrides = {}
    if case == "old_bot":
        overrides["interface_bot_id"] = settings.interface_bot_id+1
    elif case == "operation_source":
        overrides["source_key"] = "operation:circles_task_check:test"
    elif case == "unknown_user":
        overrides["request"] = {"from": {"id": 999999}, "user_chat_id": 501}
    elif case == "wrong_channel":
        overrides["request"] = {"chat": {"id": -10099, "type": "channel"}}
    elif case == "invalid_date":
        overrides["request"] = {"date": True}
    else:
        async with sessions() as session, session.begin():
            task = await session.get(Task, task_id)
            if case == "disabled_task":
                task.published = False
            elif case == "wrong_task_bot":
                task.channel_bot_id = settings.interface_bot_id+1
            else:
                task.is_test = not task.is_test
    await join_request(sessions, settings, keys, **overrides)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(TaskJoinRequest)) == 0
        assert await session.scalar(select(Customer.views)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("proof,bot_status,member_status,expected", [
    (False, "administrator", "left", "not_subscribed"),
    (True, "administrator", "kicked", "not_subscribed"),
    (True, "member", "left", "not_admin"),
    (True, "administrator", None, "unavailable"),
])
async def test_join_request_requires_fresh_admin_and_explicit_left(app, proof, bot_status, member_status, expected):
    sessions, settings, keys, task_id = await setup(app)
    if proof:
        await join_request(sessions, settings, keys)
    await tap(sessions, settings, keys, 501, f"claim:{task_id}")
    async with sessions() as session:
        identifier = await session.scalar(select(InboxEvent.id).where(InboxEvent.source_key.startswith(circles_tasks.SOURCE)))

    async def call(token, method, data):
        assert sessions.kw["bind"].sync_engine.pool.checkedout() == 0
        if data["user_id"] == settings.interface_bot_id:
            return {"status": bot_status}
        if member_status is None:
            raise TelegramError("telegram_transport")
        return {"status": member_status}

    probe = await circles_tasks.tasks_operation_preflight(sessions, settings, SimpleNamespace(call=call), keys, identifier, None)
    assert probe == {"task_check": expected}
    async with sessions() as session, session.begin():
        row = await session.get(InboxEvent, identifier)
        await circles_tasks.process_task_operation(session, settings, keys, row, json.loads(keys.decrypt(row.payload_ciphertext)), probe)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 0
        assert await session.scalar(select(func.count()).select_from(TaskChannelClaim)) == 0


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
    ("subscribed", True, 1), ("subscribed", False, 2), ("pending_request", False, 1)])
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


@pytest.mark.asyncio
async def test_reward_edit_preserves_old_claims_and_uses_new_reward_once(app, client, monkeypatch):
    from gramly_partners import circles_admin
    app.include_router(circles_admin.router)
    sessions, settings, keys, task_id = await setup(app)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 501))
        user.views = 3
        session.add(TaskChannelClaim(customer_id=user.id, channel_id=-10012, task_id=task_id, reward=3))
        session.add(TaskClaim(customer_id=user.id, task_id=task_id, reward_kind='views', reward=3))
        row = await session.get(Task, task_id)
        revision = row.revision

    async def probe(request, body):
        return {'channel_id': -10012, 'channel_url': body.channel_url, 'title': 'Channel',
            'channel_bot_id': settings.interface_bot_id, 'channel_check_status': 'ready',
            'channel_checked_at': utcnow().isoformat()}

    monkeypatch.setattr(circles_admin, 'probe_task_channel', probe)
    headers = {'X-Gramly-Partners-Admin-Secret': settings.admin_proxy_secret,
        'X-Authentik-Username': 'operator', 'X-Authentik-Groups': 'gramly-owners',
        'X-Gramly-Admin-Request': '1', 'Origin': settings.admin_origin, 'Idempotency-Key': 'task-reward-one'}
    response = await client.put(f'/api/admin/v1/partners/circles/tasks/{task_id}', headers=headers,
        json={'title': 'Channel', 'kind': 'channel', 'channel_id': -10012, 'channel_url': 'https://t.me/example',
            'reward': 1, 'published': True, 'is_test': settings.payment_environment == 'test'})
    assert response.status_code == 200 and response.json()['reward'] == 1
    assert response.json()['revision'] == revision + 1
    await tap(sessions, settings, keys, 502)
    await tap(sessions, settings, keys, 502, f'claim:{task_id}')
    async with sessions() as session, session.begin():
        row = await session.scalar(select(InboxEvent).where(InboxEvent.source_key.startswith(circles_tasks.SOURCE)))
        payload = json.loads(keys.decrypt(row.payload_ciphertext))
        for _ in range(2):
            await circles_tasks.process_task_operation(session, settings, keys, row, payload, {'task_check': 'subscribed'})
    async with sessions() as session:
        users = {u.telegram_id: u for u in await session.scalars(select(Customer))}
        assert users[501].views == 3 and users[502].views == 1
        assert sorted(await session.scalars(select(TaskChannelClaim.reward))) == [1, 3]
        assert sorted(await session.scalars(select(TaskClaim.reward))) == [1, 3]
