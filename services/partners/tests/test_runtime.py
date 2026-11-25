import asyncio
import json
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from test_owner_ui import ScreenTelegram, action, drain

from gramly_partners.bot import bot_operation, connect, registry_free
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import (
    InboxEvent,
    ManagedBot,
    Outbox,
    Owner,
    OwnerState,
    ProgramAssignment,
    StartEvent,
    utcnow,
)
from gramly_partners.owner_ui import RENDER_METHOD, ui_data
from gramly_partners.payments import _invoice_markup
from gramly_partners.telegram import Telegram, TelegramError
from gramly_partners.webhooks import router
from gramly_partners.worker import claim, hello_busy, process_inbox, process_outbox

TOKEN = "777777:" + "a" * 35


@pytest_asyncio.fixture
async def runtime(app):
    app.state.settings = app.state.settings.model_copy(update={
        "interface_webhook_secret": "s" * 32, "hello_registry_url": "https://hello.test/registry",
        "hello_registry_secret": "r" * 32, "max_webhook_body_bytes": 2048,
    })
    app.include_router(router)
    return app


async def post_update(app, update, *, secret="s" * 32, path="/webhooks/owner"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://partners.test") as c:
        return await c.post(path, json=update, headers={"X-Telegram-Bot-Api-Secret-Token": secret})


def message(identifier=1, value="/start", actor=101):
    return {"update_id": identifier, "message": {"message_id": identifier,
            "from": {"id": actor, "first_name": "Test"}, "chat": {"type": "private", "id": actor}, "text": value}}


async def test_encrypted_webhook_replay_and_token_deletion(runtime):
    update = message(value=TOKEN)
    first, second = await asyncio.gather(post_update(runtime, update), post_update(runtime, update))
    assert first.status_code == second.status_code == 200
    async with runtime.state.sessions() as session:
        rows = list(await session.scalars(select(InboxEvent)))
        deletes = list(await session.scalars(select(Outbox)))
        assert len(rows) == len(deletes) == 1
        assert TOKEN not in rows[0].payload_ciphertext
        keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
        assert TOKEN in keys.decrypt(rows[0].payload_ciphertext)
        assert deletes[0].method == "deleteMessage"
        assert "secret" not in "/webhooks/owner"


async def test_webhook_auth_validation_and_body_limit(runtime):
    assert (await post_update(runtime, message(), secret="wrong")).status_code == 403
    assert (await post_update(runtime, {"update_id": True})).status_code == 400
    assert (await post_update(runtime, {"update_id": 2, "message": "bad"})).status_code == 400
    assert (await post_update(runtime, message(value="x" * 4096))).status_code == 413
    async with runtime.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 0


async def test_claim_concurrency_and_recover_committed_event(runtime):
    await post_update(runtime, message())
    sessions, settings = runtime.state.sessions, runtime.state.settings
    claims = await asyncio.gather(claim(sessions, InboxEvent, 60), claim(sessions, InboxEvent, 60))
    item = next(value for value in claims if value)
    assert len([value for value in claims if value]) == 1
    async with sessions() as session, session.begin():
        row = await session.get(InboxEvent, item[0])
        row.lease_until = utcnow() - timedelta(seconds=1)
    recovered = await claim(sessions, InboxEvent, 60)
    assert recovered and recovered[0] == item[0] and recovered[1] != item[1]
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))) as c:
        await process_inbox(sessions, settings, Telegram(c), keys, *recovered)
        await process_inbox(sessions, settings, Telegram(c), keys, *recovered)
    async with sessions() as session:
        row = await session.get(InboxEvent, item[0])
        assert row.status == "done" and keys.decrypt(row.payload_ciphertext) == "{}"
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 2
        welcome = await session.scalar(select(Outbox).where(Outbox.method == RENDER_METHOD))
        payload = json.loads(keys.decrypt(welcome.payload_ciphertext))
        assert welcome.method == RENDER_METHOD
        assert "<blockquote>" in payload["text"] and "photo" not in payload
        assert len(payload["reply_markup"]["inline_keyboard"]) == 4


async def test_background_pause_keeps_required_client_and_owner_work(runtime):
    settings, sessions = runtime.state.settings, runtime.state.sessions
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(InboxEvent(source_key="client:123", update_id=1, payload_ciphertext=keys.encrypt("{}")))
    assert await claim(sessions, InboxEvent, 60, background_paused=True, lane="client")
    await post_update(runtime, message())
    assert await claim(sessions, InboxEvent, 60, background_paused=True, lane="owner")


@pytest.mark.parametrize("public", [False, True])
async def test_outside_owner_start_and_failure_notice_require_public_registration(runtime, public):
    from gramly_partners.worker import retry

    settings, sessions = runtime.state.settings, runtime.state.sessions
    settings.public_registration_enabled = public
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    await post_update(runtime, message(actor=303))
    item = await claim(sessions, InboxEvent, 60, lane="owner")
    await process_inbox(sessions, settings, None, keys, *item)
    async with sessions() as session, session.begin():
        owner = await session.scalar(select(Owner).where(Owner.telegram_id == 303))
        assert (owner is not None) is public
        if owner:
            assert await session.get(OwnerState, owner.id)
        event = InboxEvent(source_key="operation:onboard:303", update_id=2, actor_telegram_id=303,
                           status="processing", lease_token="failed", payload_ciphertext=keys.encrypt("{}"))
        session.add(event)
        await session.flush()
        identifier = event.id
    await retry(sessions, InboxEvent, identifier, "failed", TelegramError("invalid_token"), settings, keys)
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).order_by(Outbox.id)))
        assert len(rows) == (3 if public else 2)
        if public:
            assert "Не удалось завершить действие" in json.loads(keys.decrypt(rows[-1].payload_ciphertext))["text"]


async def test_legal_documents_are_available_outside_the_cabinet(runtime, monkeypatch):
    from gramly_partners import required_channel

    settings, sessions = runtime.state.settings, runtime.state.sessions
    settings.legal_documents_enabled = True
    settings.payment_terms_url = "https://example.test/purchase?one=1&two=2"
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    telegram = ScreenTelegram(sessions)
    membership_checks = []

    async def membership(sessions, settings, telegram, actor, *, force=False):
        membership_checks.append(actor)
        return {"allowed": False}

    monkeypatch.setattr(required_channel, "check_membership", membership)

    async def reply(update):
        calls_before = len(telegram.calls)
        assert (await post_update(runtime, update)).status_code == 200
        item = await claim(sessions, InboxEvent, 60, lane="owner")
        await process_inbox(sessions, settings, telegram, keys, *item)
        await drain(runtime, keys, telegram)
        if not any(method in {"sendMessage", "editMessageText"} for method, _ in telegram.calls[calls_before:]):
            await asyncio.sleep(1.05)  # The standalone reply is rate-limited after input cleanup.
            await drain(runtime, keys, telegram)
        result = next(payload for method, payload in reversed(telegram.calls[calls_before:])
                      if method in {"sendMessage", "editMessageText"})
        assert any(button.get("url") == "https://t.me/gramlysup"
                   for row in result["reply_markup"]["inline_keyboard"] for button in row)
        return result["text"]

    privacy = "https://partners.gramly.tech/partners/privacy.html"
    terms = "https://partners.gramly.tech/partners/terms.html"
    assert privacy in await reply(message(1, "/privacy@PartnersBot", actor=303))
    agreement = await reply(message(2, "/terms", actor=101))
    assert terms in agreement and "https://example.test/purchase?one=1&amp;two=2" in agreement
    help_reply = await reply(message(5, "/help", actor=303))
    pilot_gate = await reply(message(3, actor=303))
    channel_gate = await reply(message(4, actor=101))
    assert "закрытый тестовый доступ" in pilot_gate
    assert "Проверить подписку" in channel_gate
    assert all(privacy in value and terms in value for value in (help_reply, pilot_gate, channel_gate))
    assert membership_checks == [101]
    async with sessions() as session:
        assert await session.scalar(select(Owner).where(Owner.telegram_id == 303)) is None


async def test_worker_startup_accepts_public_registration_with_empty_allowlist(monkeypatch):
    from cryptography.fernet import Fernet

    from gramly_partners import worker
    from gramly_partners.config import Settings

    settings = Settings(interface_bot_token="fake-owner-token",
                        token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}))
    def admission_passed(_settings):
        raise RuntimeError("owner admission passed")
    monkeypatch.setattr(worker, "build_session_factory", admission_passed)
    with pytest.raises(RuntimeError, match="public registration or pilot allowlist"):
        await worker.work(settings)
    settings.public_registration_enabled = True
    with pytest.raises(RuntimeError, match="owner admission passed"):
        await worker.work(settings)


async def test_blocked_payment_tick_does_not_delay_fresh_owner_reply(runtime, monkeypatch):
    from gramly_partners import payments, worker

    provider_started, provider_release, provider_exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reply_sent = asyncio.Event()

    async def blocked_payment(*_args, **_kwargs):
        provider_started.set()
        try:
            await provider_release.wait()
        finally:
            provider_exited.set()
        return False

    class FakeTelegram:
        def __init__(self, *_args, **_kwargs):
            pass

        async def call(self, _token, method, payload=None, **_kwargs):
            if method == "sendMessage" and payload.get("chat_id") == 101:
                reply_sent.set()
            return {"message_id": 1}

    monkeypatch.setattr(payments, "tick", blocked_payment)
    monkeypatch.setattr(worker, "Telegram", FakeTelegram)
    settings = runtime.state.settings.model_copy(update={"worker_concurrency": 2, "worker_poll_seconds": 0.1})
    task = asyncio.create_task(worker.work(settings))
    try:
        await asyncio.wait_for(provider_started.wait(), timeout=3)
        # Admission happens after the provider blocks, so no pre-existing reply can satisfy this check.
        assert (await post_update(runtime, message())).status_code == 200

        async def committed_reply():
            await reply_sent.wait()
            while True:
                async with runtime.state.sessions() as session:
                    sent = await session.scalar(select(Outbox.id).where(
                        Outbox.chat_id == 101, Outbox.method == "sendMessage", Outbox.status == "sent"))
                if sent is not None:
                    return
                await asyncio.sleep(0.01)

        await asyncio.wait_for(committed_reply(), timeout=3)
        assert not provider_release.is_set() and not provider_exited.is_set()
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert provider_exited.is_set()


async def test_readiness_accepts_public_registration_with_empty_allowlist(runtime):
    from gramly_partners.main import create_app

    settings = runtime.state.settings.model_copy(update={"pilot_owner_ids": []})
    app = create_app(settings)
    assert not any(getattr(route, "path", "").startswith("/api/v1/team") for route in app.routes)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://partners.test") as c:
            assert (await c.get("/health/ready")).status_code == 503
            settings.public_registration_enabled = True
            assert (await c.get("/health/ready")).status_code == 200
            settings.interface_webhook_secret = ""
            assert (await c.get("/health/ready")).status_code == 503
    finally:
        await app.state.sessions.kw["bind"].dispose()


async def test_ambiguous_send_lease_is_not_replayed(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(Outbox(chat_id=101, method="sendMessage", status="processing", lease_token="old",
                           lease_until=utcnow()-timedelta(seconds=1), payload_ciphertext=keys.encrypt("{}")))
    assert await claim(sessions, Outbox, 60) is None
    async with sessions() as session:
        row = await session.scalar(select(Outbox))
        assert row.status == "unknown" and row.last_error_code == "send_outcome_unknown"


async def test_premium_fallback_preserves_actions_and_send_timeout():
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "custom emoji invalid"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        result = await Telegram(c).call(TOKEN, "sendMessage", {
            "text": '<tg-emoji emoji-id="123">🐊</tg-emoji> <b>GramlyPartners</b>',
            "reply_markup": {"inline_keyboard": [[{"text": "Кабинет", "icon_custom_emoji_id": "123",
                                                     "web_app": {"url": "https://partners.gramly.tech"}}],
                                                  _invoice_markup("https://t.me/$test-invoice")["inline_keyboard"][0]]}})
    assert result["message_id"] == 1 and len(calls) == 2
    button = calls[1]["reply_markup"]["inline_keyboard"][0][0]
    assert button == {"text": "Кабинет", "web_app": {"url": "https://partners.gramly.tech"}}
    assert calls[1]["reply_markup"]["inline_keyboard"][1][0] == {"text": "Оплатить", "url": "https://t.me/$test-invoice"}
    assert "tg-emoji" not in calls[1]["text"]
    async def timeout(request):
        raise httpx.ReadTimeout("test", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as c:
        with pytest.raises(TelegramError) as caught:
            await Telegram(c).call(TOKEN, "sendMessage", {"text": "test"})
        assert caught.value.ambiguous and TOKEN not in str(caught.value)


async def test_connect_conflict_does_not_overwrite_foreign_webhook(runtime):
    settings, sessions = runtime.state.settings, runtime.state.sessions
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    methods = []
    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if request.url.host == "hello.test":
            return httpx.Response(200, json={"registered": False})
        result = {"id": 777777, "is_bot": True, "first_name": "Example", "username": "example_bot"}
        if method == "getWebhookInfo":
            result = {"url": "https://foreign.test/webhook"}
        return httpx.Response(200, json={"ok": True, "result": result})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        async with sessions() as session, session.begin():
            owner = await session.get(Owner, 1)
            state = OwnerState(owner_id=1, program_id=1, step="token")
            session.add(state)
            await connect(session, settings, keys, Telegram(c), owner, state, TOKEN)
    assert "setWebhook" not in methods
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ManagedBot)) == 0


async def test_detach_preserves_history_and_leaves_new_foreign_webhook(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=777777, program_id=1, title="Example", status="detaching",
                         token_ciphertext=keys.encrypt(TOKEN), webhook_secret="secret", revision=3)
        session.add(bot)
        await session.flush()
        session.add(ProgramAssignment(bot_id=bot.id, program_id=1))
        event = InboxEvent(source_key=f"operation:{bot.id}", update_id=3, bot_id=bot.id,
                           payload_ciphertext=keys.encrypt("{}"))
        session.add(event)
        await session.flush()
        bot_id, event_id = bot.id, event.id
    calls = []
    def handler(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"ok": True, "result": {"url": "https://new-service.test/webhook"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        async with sessions() as session, session.begin():
            event = await session.get(InboxEvent, event_id)
            await bot_operation(session, settings, keys, Telegram(c), event, {"kind": "detach", "revision": 3})
    assert calls == ["getWebhookInfo"]
    async with sessions() as session:
        bot = await session.get(ManagedBot, bot_id)
        assert bot.status == "detached" and bot.token_ciphertext is None and bot.webhook_secret is None
        assert await session.scalar(select(func.count()).select_from(ProgramAssignment)) == 1


async def test_hello_pressure_fail_closed_and_clear():
    async def handler(request):
        assert "+" in request.url.params["query"]
        return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [0, "0"]}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await hello_busy(c, "")
        assert not await hello_busy(c, "https://prometheus.test/api/v1/query")
        with pytest.raises(TelegramError):
            await registry_free(c, type("Settings", (), {"hello_registry_url": "", "hello_registry_secret": ""})(), 1)


async def test_client_start_records_isolated_test_cohort(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=777777, program_id=1, status="active",
                         token_ciphertext=keys.encrypt(TOKEN), webhook_secret="c" * 32)
        session.add(bot)
        await session.flush()
        bot_id = bot.id
    assert (await post_update(runtime, message(actor=303), secret="wrong", path=f"/webhooks/clients/{bot_id}")).status_code == 403
    assert (await post_update(runtime, message(actor=303), secret="c" * 32, path=f"/webhooks/clients/{bot_id}")).status_code == 200
    item = await claim(sessions, InboxEvent, 60)
    async with httpx.AsyncClient() as c:
        await process_inbox(sessions, settings, Telegram(c), keys, *item)
    async with sessions() as session:
        rows = list(await session.scalars(select(StartEvent)))
        assert len(rows) == 1 and rows[0].telegram_user_id == 303 and rows[0].is_test


async def test_outbox_send_commits_receipt(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(Outbox(chat_id=101, payload_ciphertext=keys.encrypt(json.dumps({"chat_id": 101, "text": "test"}))))
    item = await claim(sessions, Outbox, 60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))) as c:
        await process_outbox(sessions, settings, Telegram(c), keys, *item)
        await process_outbox(sessions, settings, Telegram(c), keys, *item)
    async with sessions() as session:
        row = await session.get(Outbox, item[0])
        assert row.status == "sent" and row.sent_at and keys.decrypt(row.payload_ciphertext) == "{}"


@pytest.mark.parametrize("method", ["sendMessage", "sendPhoto"])
async def test_paused_client_outbox_is_cancelled_without_resume_replay(runtime, method):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    payload = {"chat_id": 303, **({"text": "test"} if method == "sendMessage" else {"photo": "fixture"})}
    async with sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=777777, program_id=1, status="active",
                         token_ciphertext=keys.encrypt(TOKEN))
        session.add(bot)
        await session.flush()
        bot_id = bot.id
        session.add(Outbox(bot_id=bot_id, chat_id=303, method=method,
                           payload_ciphertext=keys.encrypt(json.dumps(payload))))
    item = await claim(sessions, Outbox, 60)
    assert item
    async with sessions() as session, session.begin():
        (await session.get(ManagedBot, bot_id)).status = "paused"
    calls = []
    class Recorder:
        async def call(self, token, method, payload):
            calls.append((token, method, payload))
            return {"message_id": 1}
    telegram = Recorder()
    await process_outbox(sessions, settings, telegram, keys, *item)
    assert calls == []
    async with sessions() as session, session.begin():
        row = await session.get(Outbox, item[0])
        assert (row.status, row.lease_token, row.lease_until, row.sent_at, row.last_error_code) == (
            "cancelled", None, None, None, None)
        assert keys.decrypt(row.payload_ciphertext) == "{}"
        bot = await session.get(ManagedBot, bot_id)
        assert bot.status == "paused" and bot.last_error_code is None
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 1
        bot.status = "active"
    for _ in range(2):
        await process_outbox(sessions, settings, telegram, keys, *item)
    assert calls == []
    assert await claim(sessions, Outbox, 60) is None
    async with sessions() as session, session.begin():
        session.add(Outbox(bot_id=bot_id, chat_id=303, method=method,
                           payload_ciphertext=keys.encrypt(json.dumps(payload))))
    fresh = await claim(sessions, Outbox, 60)
    assert fresh and fresh[0] != item[0]
    await process_outbox(sessions, settings, telegram, keys, *fresh)
    assert calls == [(TOKEN, method, payload)]
    async with sessions() as session:
        assert (await session.get(Outbox, item[0])).status == "cancelled"
        assert (await session.get(Outbox, fresh[0])).status == "sent"


async def test_lane_and_source_fairness(runtime):
    sessions = runtime.state.sessions
    keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        for index in range(20):
            session.add(InboxEvent(source_key="client:1", update_id=index, payload_ciphertext=keys.encrypt("{}")))
            session.add(InboxEvent(source_key="owner", update_id=index, actor_telegram_id=101,
                                   payload_ciphertext=keys.encrypt("{}")))
        session.add(InboxEvent(source_key="client:2", update_id=100, payload_ciphertext=keys.encrypt("{}")))
        session.add(InboxEvent(source_key="owner", update_id=100, actor_telegram_id=202,
                               payload_ciphertext=keys.encrypt("{}")))
    cursors = {}
    first = await claim(sessions, InboxEvent, 60, lane="owner", cursors=cursors)
    second = await claim(sessions, InboxEvent, 60, lane="owner", cursors=cursors)
    async with sessions() as session:
        assert (await session.get(InboxEvent, first[0])).actor_telegram_id == 101
        assert (await session.get(InboxEvent, second[0])).actor_telegram_id == 202
    first = await claim(sessions, InboxEvent, 60, lane="client", cursors=cursors)
    second = await claim(sessions, InboxEvent, 60, lane="client", cursors=cursors)
    async with sessions() as session:
        assert (await session.get(InboxEvent, first[0])).source_key == "client:1"
        assert (await session.get(InboxEvent, second[0])).source_key == "client:2"


async def test_outbox_deletion_priority_stays_within_fair_source_turn(runtime):
    sessions = runtime.state.sessions
    keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
    payload = keys.encrypt("{}")
    own_reply = Outbox(chat_id=101, payload_ciphertext=payload)
    first_delete = Outbox(chat_id=101, method="deleteMessage", payload_ciphertext=payload)
    second_delete = Outbox(chat_id=101, method="deleteMessage", payload_ciphertext=payload)
    other_reply = Outbox(chat_id=202, payload_ciphertext=payload)
    payment = Outbox(chat_id=999, method="answerPreCheckoutQuery", payload_ciphertext=payload)
    async with sessions() as session, session.begin():
        session.add_all([own_reply, first_delete, second_delete, other_reply, payment])
    cursors = {"outbox": "0:999"}
    item = await claim(sessions, Outbox, 60, cursors=cursors)
    assert item[0] == payment.id
    claimed = []
    for _ in range(4):
        item = await claim(sessions, Outbox, 60, lane="reply", cursors=cursors)
        claimed.append(item[0])
    assert claimed == [first_delete.id, other_reply.id, second_delete.id, own_reply.id]


async def test_cooldown_blocks_later_chat_reply_but_not_other_chats(runtime):
    sessions = runtime.state.sessions
    keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(Outbox(chat_id=101, due_at=utcnow()+timedelta(minutes=1), payload_ciphertext=keys.encrypt("{}")))
        await session.flush()
        for _ in range(10):
            session.add(Outbox(chat_id=101, payload_ciphertext=keys.encrypt("{}")))
        session.add(Outbox(chat_id=202, payload_ciphertext=keys.encrypt("{}")))
    item = await claim(sessions, Outbox, 60)
    async with sessions() as session:
        assert (await session.get(Outbox, item[0])).chat_id == 202
    assert await claim(sessions, Outbox, 60) is None


async def test_revoked_token_detaches_locally(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=777777, program_id=1, title="Test", status="detaching",
                         token_ciphertext=keys.encrypt(TOKEN), webhook_secret="secret", revision=3)
        session.add(bot)
        await session.flush()
        session.add(ProgramAssignment(bot_id=bot.id, program_id=1))
        event = InboxEvent(source_key=f"operation:{bot.id}", update_id=3, bot_id=bot.id,
                           payload_ciphertext=keys.encrypt("{}"))
        session.add(event)
        await session.flush()
        bot_id, event_id = bot.id, event.id
    calls = []
    def rejected(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(401, json={"ok": False, "error_code": 401})
    async with httpx.AsyncClient(transport=httpx.MockTransport(rejected)) as c:
        async with sessions() as session, session.begin():
            event = await session.get(InboxEvent, event_id)
            await bot_operation(session, settings, keys, Telegram(c), event, {"kind": "detach", "revision": 3})
    assert calls == ["getWebhookInfo"]
    async with sessions() as session:
        bot = await session.get(ManagedBot, bot_id)
        assert bot.status == "detached" and bot.token_ciphertext is None
        assert bot.last_error_code == "remote_cleanup_unconfirmed"


async def test_owner_token_receipt_does_not_wait_for_telegram(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, program_id=1, step="token"))
    await post_update(runtime, message(value=TOKEN))
    item = await claim(sessions, InboxEvent, 60, lane="owner")
    async def forbidden(request):
        pytest.fail("Receiving token must not call Telegram inline")
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as c:
        await process_inbox(sessions, settings, Telegram(c), keys, *item)
    async with sessions() as session:
        queued = await session.scalar(select(InboxEvent).where(InboxEvent.source_key.like("operation:onboard:%")))
        assert queued and TOKEN not in queued.payload_ciphertext and TOKEN in keys.decrypt(queued.payload_ciphertext)
    await post_update(runtime, message(2))
    assert await claim(sessions, InboxEvent, 60, lane="owner")


@pytest.mark.parametrize("actor", [101, 303])
async def test_complete_onboarding_mock_sale_payout_and_disconnect(runtime, client, actor):
    from test_finance_and_api import admin, login, sale

    sessions, settings = runtime.state.sessions, runtime.state.settings
    settings.public_registration_enabled = actor == 303
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    remote = {"url": ""}
    calls = []
    def transport(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if request.url.host == "hello.test":
            return httpx.Response(200, json={"registered": False})
        result = True
        if method == "getMe":
            result = {"id": 777777, "is_bot": True, "first_name": "<Test & bot>", "username": "test_bot"}
        elif method == "getWebhookInfo":
            result = {"url": remote["url"]}
        elif method == "setWebhook":
            body = json.loads(request.content)
            assert body["secret_token"] not in body["url"]
            remote["url"] = body["url"]
        elif method == "deleteWebhook":
            remote["url"] = ""
        return httpx.Response(200, json={"ok": True, "result": result})
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
        telegram = Telegram(c)
        await post_update(runtime, message(actor=actor))
        item = await claim(sessions, InboxEvent, 60, lane="owner")
        await process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session, session.begin():
            owner = await session.scalar(select(Owner).where(Owner.telegram_id == actor))
            state = await session.get(OwnerState, owner.id)
            state.program_id, state.step = 1, "token"
        await post_update(runtime, message(2, value=TOKEN, actor=actor))
        for lane in ("owner", "operation", "operation"):
            item = await claim(sessions, InboxEvent, 60, lane=lane)
            assert item
            await process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session:
            bot = await session.scalar(select(ManagedBot))
            assert bot.status == "active" and bot.token_ciphertext != TOKEN
            bot_id, revision = bot.id, bot.revision
        assert remote["url"].endswith(f"/webhooks/clients/{bot_id}")
        created = await sale(client, bot_id)
        assert created.status_code == 200 and created.json()["owner_income_usd"] == "72.00"
        owner_headers = await login(client, actor)
        dashboard = (await client.get("/api/v1/dashboard")).json()
        assert dashboard["balance"]["available_usd"] == "72.00" and dashboard["is_test"]
        payout = await client.post("/api/v1/payouts", json={"amount_usd": "10.00"},
                                   headers={**owner_headers, "Idempotency-Key": "runtime-payout-01"})
        assert payout.status_code == 200
        paid = await client.post(f"/api/admin/v1/partners/payouts/{payout.json()['id']}/actions",
                                 json={"action": "approve", "reason": "Mock integration test"},
                                 headers=admin("runtime-approve-01"))
        assert paid.status_code == 200 and paid.json()["status"] == "paid"
        response = await client.post(f"/api/v1/bots/{bot_id}/actions", json={"action": "detach", "revision": revision},
                                     headers={**owner_headers, "Idempotency-Key": "runtime-detach-01"})
        assert response.status_code == 200 and response.json()["status"] == "detaching"
        item = await claim(sessions, InboxEvent, 60, lane="operation")
        await process_inbox(sessions, settings, telegram, keys, *item)
    assert remote["url"] == "" and calls.count("setWebhook") == calls.count("deleteWebhook") == 1
    history = await client.get("/api/v1/sales")
    assert history.status_code == 200 and history.json()["total"] == 1
    final = (await client.get("/api/v1/dashboard")).json()
    assert final["balance"] == {"available_usd": "62.00", "reserved_usd": "0.00", "stars_equivalent_usd": "0.00"}
    async with sessions() as session:
        bot = await session.get(ManagedBot, bot_id)
        assert bot.status == "detached" and bot.token_ciphertext is None
        for row in await session.scalars(select(Outbox)):
            assert TOKEN not in keys.decrypt(row.payload_ciphertext)


async def test_long_program_description_is_escaped_and_keeps_connect_action(runtime):
    from gramly_partners.models import Program

    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        program = await session.get(Program, 1)
        program.description = "<unsafe>&" * 900
    update = {"update_id": 1, "callback_query": {"id": "callback", "from": {"id": 101}, "data": "program:1",
               "message": {"message_id": 5, "chat": {"id": 101, "type": "private"}}}}
    await post_update(runtime, update)
    item = await claim(sessions, InboxEvent, 60, lane="owner")
    async with httpx.AsyncClient() as c:
        await process_inbox(sessions, settings, Telegram(c), keys, *item)
    async with sessions() as session:
        state = await session.get(OwnerState, 1)
        ui = ui_data(state)
        pages = ui["pages"]
        assert len(pages) > 1 and all("<unsafe>" not in page for page in pages)
        assert "&lt;unsafe&gt;" in pages[0]
        assert "connect:1" in ui["actions"].values()
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == RENDER_METHOD)) == 1


def rendered_text(value):
    from html.parser import HTMLParser

    class TextParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []
        def handle_data(self, data):
            self.parts.append(data)
    parser = TextParser()
    parser.feed(value)
    return "".join(parser.parts)


async def test_emoji_description_obeys_utf16_budget_without_losing_content(runtime):
    from gramly_partners.models import Program

    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    description = "😀<&" * 2000
    async with sessions() as session, session.begin():
        program = await session.get(Program, 1)
        program.name, program.description = "<ПП & 😀>", description
    update = {"update_id": 1, "callback_query": {"id": "callback", "from": {"id": 101}, "data": "program:1",
               "message": {"message_id": 5, "chat": {"id": 101, "type": "private"}}}}
    await post_update(runtime, update)
    item = await claim(sessions, InboxEvent, 60, lane="owner")
    async with httpx.AsyncClient() as client:
        await process_inbox(sessions, settings, Telegram(client), keys, *item)
    async with sessions() as session:
        ui = ui_data(await session.get(OwnerState, 1))
    pages = ui["pages"]
    assert len(pages) >= 3
    assert all(len(rendered_text(page).encode("utf-16-le")) // 2 <= 4096 for page in pages)
    import re
    from html import unescape
    reconstructed = "".join(unescape(re.search(r"<blockquote>(.*?)</blockquote>", page, re.S)[1]) for page in pages)
    assert reconstructed == description
    assert "connect:1" in ui["actions"].values() and "page:1" in ui["actions"].values()


async def test_emoji_faq_is_bounded_and_keeps_menu_on_last_chunk(runtime):
    from gramly_partners.models import Faq

    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add_all([Faq(question="😀<faq>&" * 20, answer="😀" * 650) for _ in range(4)])
    update = {"update_id": 1, "callback_query": {"id": "faq", "from": {"id": 101}, "data": "faq",
               "message": {"message_id": 5, "chat": {"id": 101, "type": "private"}}}}
    await post_update(runtime, update)
    item = await claim(sessions, InboxEvent, 60, lane="owner")
    async with httpx.AsyncClient() as client:
        await process_inbox(sessions, settings, Telegram(client), keys, *item)
    async with sessions() as session:
        ui = ui_data(await session.get(OwnerState, 1))
    assert len(ui["pages"]) >= 2
    assert all(len(rendered_text(page).encode("utf-16-le")) // 2 <= 4096 for page in ui["pages"])
    assert all("<faq>" not in page for page in ui["pages"])
    assert "menu" in ui["actions"].values() and "page:1" in ui["actions"].values()


async def test_invalid_token_has_explicit_retry_without_overwriting_newer_fsm(runtime):
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, program_id=1, step="token", revision=1))
    calls = {"getMe": 0}
    def transport(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if request.url.host == "hello.test":
            return httpx.Response(200, json={"registered": False})
        if method == "getMe":
            calls["getMe"] += 1
            if calls["getMe"] == 1:
                return httpx.Response(401, json={"ok": False, "error_code": 401})
            result = {"id": 777777, "is_bot": True, "first_name": "Retried bot", "username": "retry_bot"}
        else:
            result = {"url": ""}
        return httpx.Response(200, json={"ok": True, "result": result})
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        telegram = Telegram(client)
        await post_update(runtime, message(1, TOKEN))
        item = await claim(sessions, InboxEvent, 60, lane="owner")
        await process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session, session.begin():
            state = await session.get(OwnerState, 1)
            state.step, state.revision = "newer-choice", 99
        item = await claim(sessions, InboxEvent, 60, lane="operation")
        await process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session:
            state = await session.get(OwnerState, 1)
            assert (state.step, state.revision) == ("newer-choice", 99)
        await drain(runtime, keys, ScreenTelegram(sessions))
        retry_token, anchor = await action(runtime, "connect:1")
        callback = {"update_id": 2, "callback_query": {"id": "retry", "from": {"id": 101},
                    "data": retry_token, "message": {"message_id": anchor,
                    "chat": {"id": 101, "type": "private"}}}}
        await post_update(runtime, callback)
        item = await claim(sessions, InboxEvent, 60, lane="owner")
        await process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session:
            assert (await session.get(OwnerState, 1)).step == "token"
        await post_update(runtime, message(3, TOKEN))
        for lane in ("owner", "operation"):
            item = await claim(sessions, InboxEvent, 60, lane=lane)
            await process_inbox(sessions, settings, telegram, keys, *item)
    async with sessions() as session:
        bot = await session.scalar(select(ManagedBot))
        assert bot and bot.status == "connecting" and calls["getMe"] == 2
        assert (await session.get(OwnerState, 1)).step == "menu"


async def test_webhook_http_metrics_separate_committed_admission_and_rejection(runtime):
    from prometheus_client.parser import text_string_to_metric_families

    from gramly_partners.main import create_app

    app = create_app(runtime.state.settings)
    async def counts(client):
        response = await client.get("/metrics/")
        assert response.status_code == 200
        observed = {}
        buckets = set()
        for family in text_string_to_metric_families(response.text):
            for sample in family.samples:
                if sample.name == "partners_webhook_duration_seconds_count":
                    assert set(sample.labels) == {"kind", "status"}
                    observed[(sample.labels["kind"], sample.labels["status"])] = sample.value
                elif sample.name == "partners_webhook_duration_seconds_bucket":
                    buckets.add(sample.labels["le"])
        return observed, buckets
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url="https://partners.test") as client:
            before, _ = await counts(client)
            accepted = await client.post("/webhooks/owner", json=message(), headers={
                "X-Telegram-Bot-Api-Secret-Token": "s" * 32})
            assert accepted.status_code == 200
            async with app.state.sessions() as session:
                assert await session.scalar(select(func.count(InboxEvent.id))) == 1
            after_accept, buckets = await counts(client)
            assert after_accept[("owner", "200")] == before.get(("owner", "200"), 0) + 1
            assert "0.25" in buckets
            denied = await client.post("/webhooks/owner", json=message(2), headers={
                "X-Telegram-Bot-Api-Secret-Token": "wrong"})
            assert denied.status_code == 403
            after_reject, _ = await counts(client)
            assert after_reject[("owner", "403")] == before.get(("owner", "403"), 0) + 1
            assert after_reject[("owner", "200")] == after_accept[("owner", "200")]
            async with app.state.sessions() as session:
                assert await session.scalar(select(func.count(InboxEvent.id))) == 1
    finally:
        await app.state.sessions.kw["bind"].dispose()


async def test_media_lane_rotates_sources_while_first_chat_keeps_a_backlog(runtime):
    sessions = runtime.state.sessions
    keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        rows = [Outbox(chat_id=chat, method="sendVideoNote", payload_ciphertext=keys.encrypt("{}"))
                for chat in (101, 202, 101)]
        session.add_all(rows)
    cursors = {}
    for expected in (rows[0].id, rows[1].id, rows[2].id):
        claimed = await claim(sessions, Outbox, 60, lane="media", cursors=cursors)
        assert claimed and claimed[0] == expected
        async with sessions() as session, session.begin():
            row = await session.get(Outbox, expected)
            row.status, row.lease_token, row.lease_until = "sent", None, None


async def test_blocked_onboarding_does_not_delay_owner_or_buyer(runtime, monkeypatch):
    from gramly_partners import worker
    sessions, settings = runtime.state.sessions, runtime.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(ManagedBot(id=1, owner_id=1, telegram_id=111111, program_id=1, status='active',
                              token_ciphertext=keys.encrypt('fake-client'), webhook_secret='c' * 32))
        await session.flush()
        session.add(ProgramAssignment(bot_id=1, program_id=1))
        session.add(InboxEvent(source_key='operation:onboard:2', update_id=1, actor_telegram_id=202,
                    payload_ciphertext=keys.encrypt(json.dumps({'kind': 'connect_token', 'owner_id': 2,
                    'program_id': 1, 'token': TOKEN}))))
    operation_started, blocked = asyncio.Event(), asyncio.Event()
    owner_sent, buyer_sent = asyncio.Event(), asyncio.Event()
    class FakeTelegram:
        def __init__(self, client, *_args, **_kwargs):
            self.client = client
        async def call(self, token, method, payload=None, **kwargs):
            if method == 'getMe':
                operation_started.set()
                await blocked.wait()
            if method == 'sendMessage':
                if payload['chat_id'] == 101:
                    owner_sent.set()
                if payload['chat_id'] == 303:
                    buyer_sent.set()
            return {'message_id': 1001}
    monkeypatch.setattr(worker, 'Telegram', FakeTelegram)
    task = asyncio.create_task(worker.work(settings.model_copy(update={'worker_poll_seconds': .1})))
    try:
        await asyncio.wait_for(operation_started.wait(), 3)
        assert (await post_update(runtime, message())).status_code == 200
        assert (await post_update(runtime, message(2, actor=303), path='/webhooks/clients/1', secret='c'*32)).status_code == 200
        await asyncio.wait_for(asyncio.gather(owner_sent.wait(), buyer_sent.wait()), 3)
        assert not blocked.is_set() and not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('value, expected', [('0', False), ('1', True), ('NaN', True), ('missing', True)])
async def test_shared_pressure_protects_both_products_and_fails_closed(value, expected):
    def prometheus(request):
        query = request.url.params['query']
        for metric in ('welcome_oldest_pending_age_seconds', 'partners_oldest_pending_age_seconds',
                       'welcome_queue_metrics_updated_seconds', 'partners_queue_metrics_updated_seconds'):
            assert metric in query
        assert 'required_delivery' in query and 'owner_reply' in query
        assert 'min(' in query and 'or vector(0)' not in query
        result = [] if value == 'missing' else [{'value': [0, value]}]
        return httpx.Response(200, json={'status': 'success', 'data': {'result': result}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(prometheus)) as client:
        assert await hello_busy(client, 'https://prometheus.test/api/v1/query') is expected


async def test_malformed_shared_diagnostics_pause_optional_work_without_crashing():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=[]))) as client:
        assert await hello_busy(client, 'https://prometheus.test/api/v1/query')


async def test_callback_ack_precedes_cleanup_without_bypassing_screen_fifo(runtime):
    sessions = runtime.state.sessions
    keys = TokenKeyring.parse(runtime.state.settings.token_encryption_keys)
    payload = keys.encrypt("{}")
    screen = Outbox(chat_id=101, method="sendMessage", payload_ciphertext=payload)
    cleanup = Outbox(chat_id=101, method="deleteMessage", payload_ciphertext=payload)
    ack = Outbox(chat_id=101, method="answerCallbackQuery", payload_ciphertext=payload)
    next_screen = Outbox(chat_id=101, method="sendMessage", payload_ciphertext=payload)
    async with sessions() as session, session.begin():
        session.add_all([screen, cleanup, ack, next_screen])
    assert (await claim(sessions, Outbox, 60, lane="reply"))[0] == ack.id
    assert (await claim(sessions, Outbox, 60, lane="reply"))[0] == cleanup.id
    assert (await claim(sessions, Outbox, 60, lane="reply"))[0] == screen.id
    assert await claim(sessions, Outbox, 60, lane="reply") is None


@pytest.mark.parametrize("method", ["sendMessage", "sendVideoNote"])
async def test_optional_circles_notice_does_not_keep_critical_pressure_active(app, method):
    from gramly_partners import worker
    sessions = app.state.sessions
    async with sessions() as session, session.begin():
        session.add(Outbox(chat_id=301, method=method, payload_ciphertext="fixture", circles_notice=True,
                           due_at=utcnow() - timedelta(days=2)))
    await worker.update_metrics(sessions)
    assert worker.AGE.labels("outbox")._value.get() >= 86400
    assert worker.AGE.labels("reply")._value.get() == 0
    assert worker.AGE.labels("required_delivery")._value.get() == 0
    async with sessions() as session:
        assert await session.scalar(select(Outbox.id).where(worker.REQUIRED_OWNER_REPLY,
            Outbox.status.in_(["pending", "processing"]), Outbox.due_at < utcnow() - timedelta(seconds=5))) is None
    assert await claim(sessions, Outbox, 60, background_paused=True,
                       lane="media" if method == "sendVideoNote" else "reply") is None


@pytest.mark.parametrize("method", ["sendMessage", "sendVideoNote"])
async def test_required_reply_still_blocks_background_and_passes_a_waiting_notice(app, method):
    from gramly_partners import worker
    sessions = app.state.sessions
    async with sessions() as session, session.begin():
        session.add(Outbox(chat_id=301, method=method, payload_ciphertext="fixture", circles_notice=True,
                           due_at=utcnow() - timedelta(days=2)))
        required = Outbox(chat_id=301, method=method, payload_ciphertext="fixture",
                          due_at=utcnow() - timedelta(seconds=30))
        session.add(required)
        await session.flush()
        ident = required.id
    await worker.update_metrics(sessions)
    assert 29 <= worker.AGE.labels("reply")._value.get() < 60
    async with sessions() as session:
        assert await session.scalar(select(Outbox.id).where(worker.REQUIRED_OWNER_REPLY,
            Outbox.status.in_(["pending", "processing"]), Outbox.due_at < utcnow() - timedelta(seconds=5))) == ident
    claimed = await claim(sessions, Outbox, 60, background_paused=True,
                          lane="media" if method == "sendVideoNote" else "reply")
    assert claimed and claimed[0] == ident
