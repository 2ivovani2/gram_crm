import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_owner_ui import ScreenTelegram, action, dispatch, drain

from gramly_partners import worker
from gramly_partners.bot import enqueue
from gramly_partners.config import Settings
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import InboxEvent, ManagedBot, Outbox, OwnerState, utcnow
from gramly_partners.owner_ui import RENDER_METHOD, prepare_owner_notice, stage_screen, ui_data
from gramly_partners.telegram import TelegramError


def test_bridge_flag_is_operational_and_defaults_to_modern(monkeypatch):
    monkeypatch.delenv("PARTNERS_OWNER_UI_ENABLED", raising=False)
    assert Settings().owner_ui_enabled
    monkeypatch.setenv("PARTNERS_OWNER_UI_ENABLED", "false")
    assert not Settings().owner_ui_enabled


async def test_fresh_legacy_navigation_and_connection_never_create_ui_state(app):
    app.state.settings.owner_ui_enabled = False
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    await dispatch(app, keys)
    for route in ("programs", "category:adult", "program:1", "connect:1"):
        await dispatch(app, keys, callback=route, message_id=123)
    async with app.state.sessions() as session:
        state = await session.get(OwnerState, 1)
        assert state.step == "token" and state.program_id == 1
        assert "ui" not in (state.data or {})
        rows = list(await session.scalars(select(Outbox)))
        assert all(row.method in {"sendMessage", "answerCallbackQuery", "deleteMessage"} for row in rows)
        payloads = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows]
        assert all(not any(key.startswith("_") for key in payload) for payload in payloads)
        controls = [button["callback_data"] for payload in payloads
                    for row in payload.get("reply_markup", {}).get("inline_keyboard", [])
                    for button in row if "callback_data" in button]
        assert "connect:1" in controls and all(not value.startswith("ui:") for value in controls)


async def test_legacy_long_sections_emit_all_pages_without_pagination_tokens(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    async with app.state.sessions() as session, session.begin():
        state = OwnerState(owner_id=1, step="menu", data={})
        session.add(state)
        session.info.update(owner_ui_enabled=False, owner_ui_state=state)
        stage_screen(session, keys, 101, "first", {"inline_keyboard": [[{"text": "Меню", "callback_data": "menu"}]]},
                     pages=["first", "second", "third"])
    async with app.state.sessions() as session:
        rows = list(await session.scalars(select(Outbox).order_by(Outbox.id)))
        assert [json.loads(keys.decrypt(row.payload_ciphertext))["text"] for row in rows] == ["first", "second", "third"]
        assert all(row.method == "sendMessage" for row in rows)
        assert "ui" not in (await session.get(OwnerState, 1)).data


async def test_bridge_reads_modern_callbacks_and_keeps_stale_connection_guard(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys)
    await drain(app, keys, telegram)
    app.state.settings.owner_ui_enabled = False
    token, anchor = await action(app, "programs")
    await dispatch(app, keys, callback=token, message_id=anchor)
    await drain(app, keys, telegram)
    assert telegram.calls[-1][0] == "editMessageText"
    await dispatch(app, keys, callback="connect:1", message_id=1)
    await drain(app, keys, telegram)
    async with app.state.sessions() as session:
        state = await session.get(OwnerState, 1)
        assert state.step == "menu" and ui_data(state)["message_id"] == anchor
        assert ui_data(state)["revision"]


@pytest.mark.parametrize("modern", [False, True])
async def test_bridge_async_and_retry_notices_preserve_protocol_and_correlation(app, modern):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    if modern:
        await dispatch(app, keys)
    app.state.settings.owner_ui_enabled = False
    async with app.state.sessions() as session, session.begin():
        await prepare_owner_notice(session, app.state.settings, 101)
        session.info["owner_ui_request_id"] = "correlated-onboarding"
        enqueue(session, keys, 101, "Готово")
        row = InboxEvent(source_key="operation:onboard:1", update_id=999, actor_telegram_id=101,
                         payload_ciphertext=keys.encrypt(json.dumps({"request_id": "correlated-onboarding"})),
                         status="processing", lease_token="bridge-lease", lease_until=utcnow() + timedelta(seconds=60))
        session.add(row)
        await session.flush()
        identifier = row.id
    await worker.retry(app.state.sessions, InboxEvent, identifier, "bridge-lease", TelegramError("invalid_token"),
                       app.state.settings, keys)
    async with app.state.sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.method.in_([RENDER_METHOD, "sendMessage"]))
                                         .order_by(Outbox.id)))
        notices = rows[-2:]
        assert all(row.method == (RENDER_METHOD if modern else "sendMessage") for row in notices)
        for row in notices:
            payload = json.loads(keys.decrypt(row.payload_ciphertext))
            assert bool(payload.get("_notice")) is modern
            assert (payload.get("_request_id") == "correlated-onboarding") is modern
        state = await session.get(OwnerState, 1)
        assert bool(state and ui_data(state)) is modern


@pytest.mark.parametrize("modern", [False, True])
async def test_bridge_unknown_send_is_never_replayed(app, modern):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    app.state.settings.owner_ui_enabled = modern
    await dispatch(app, keys)
    async with app.state.sessions() as session, session.begin():
        # Isolate send uncertainty from the independently tested input-cleanup rate limiter.
        await session.execute(update(Outbox).where(Outbox.method == "deleteMessage").values(status="cancelled"))
    class Unknown(ScreenTelegram):
        async def call(self, token, method, payload=None, **kwargs):
            if method == "sendMessage":
                raise TelegramError("telegram_transport", retry_after=5, ambiguous=True)
            return await super().call(token, method, payload, **kwargs)
    telegram = Unknown(app.state.sessions)
    while item := await worker.claim(app.state.sessions, Outbox, 60, lane="reply"):
        try:
            await worker.process_outbox(app.state.sessions, app.state.settings, telegram, keys, *item)
        except TelegramError as exc:
            await worker.retry(app.state.sessions, Outbox, *item, exc, app.state.settings, keys)
    async with app.state.sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.method == "sendMessage")))
        assert len(rows) == 1 and rows[0].status == "unknown"
        state = await session.get(OwnerState, 1)
        assert not ui_data(state).get("message_id")


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("kind", ["connect_token", "configure"])
async def test_bridge_operation_completion_uses_existing_owner_protocol(app, monkeypatch, modern, kind):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    if modern:
        await dispatch(app, keys)
    app.state.settings.owner_ui_enabled = False
    async def preflight(*args):
        return None, {}
    monkeypatch.setattr(worker, "inbox_preflight", preflight)
    async def operation(session, settings, keys, *args):
        enqueue(session, keys, 101, "Операция завершена")
    monkeypatch.setattr(worker, "connect", operation)
    monkeypatch.setattr(worker, "bot_operation", operation)
    async with app.state.sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=9999, program_id=1, status="connecting")
        session.add(bot)
        await session.flush()
        payload = {"kind": kind, "owner_id": 1, "program_id": 1, "token": "test-only", "request_id": "request-bridge"}
        row = InboxEvent(source_key="operation:onboard:1" if kind == "connect_token" else f"operation:{bot.id}",
                         update_id=991, actor_telegram_id=101, bot_id=None if kind == "connect_token" else bot.id,
                         payload_ciphertext=keys.encrypt(json.dumps(payload)), status="processing",
                         lease_token="bridge-operation", lease_until=utcnow() + timedelta(seconds=60))
        session.add(row)
        await session.flush()
        identifier = row.id
    await worker.process_inbox(app.state.sessions, app.state.settings, ScreenTelegram(app.state.sessions), keys,
                               identifier, "bridge-operation")
    async with app.state.sessions() as session:
        notice = await session.scalar(select(Outbox).where(Outbox.chat_id == 101).order_by(Outbox.id.desc()))
        assert notice.method == (RENDER_METHOD if modern else "sendMessage")
        payload = json.loads(keys.decrypt(notice.payload_ciphertext))
        assert (payload.get("_request_id") == "request-bridge") is modern
        assert (await session.get(InboxEvent, identifier)).status == "done"
        state = await session.get(OwnerState, 1)
        assert bool(state and ui_data(state)) is modern


@pytest.mark.parametrize("modern", [False, True])
async def test_bridge_bot_failure_notice_uses_existing_owner_protocol(app, modern):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    if modern:
        await dispatch(app, keys)
    app.state.settings.owner_ui_enabled = False
    async with app.state.sessions() as session, session.begin():
        bot = ManagedBot(owner_id=1, telegram_id=9999, program_id=1, status="active")
        session.add(bot)
        await session.flush()
        row = Outbox(bot_id=bot.id, chat_id=303, method="sendMessage", payload_ciphertext=keys.encrypt("{}"),
                     status="processing", lease_token="bridge-outbox", lease_until=utcnow() + timedelta(seconds=60))
        session.add(row)
        await session.flush()
        identifier = row.id
    await worker.retry(app.state.sessions, Outbox, identifier, "bridge-outbox", TelegramError("token_revoked"),
                       app.state.settings, keys)
    async with app.state.sessions() as session:
        notice = await session.scalar(select(Outbox).where(Outbox.chat_id == 101).order_by(Outbox.id.desc()))
        assert notice.method == (RENDER_METHOD if modern else "sendMessage")
        state = await session.get(OwnerState, 1)
        assert bool(state and ui_data(state)) is modern


async def test_fresh_bridge_member_recheck_opens_menu_without_stale_message(app):
    app.state.settings.owner_ui_enabled = False
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    await dispatch(app, keys, membership={"allowed": False})
    await dispatch(app, keys, callback="required-channel:check", message_id=123, membership={"allowed": True})
    async with app.state.sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()))
        payload = json.loads(keys.decrypt(row.payload_ciphertext))
        assert "Выберите программу" in payload["text"] and "устарел" not in payload["text"]
        assert "ui" not in ((await session.get(OwnerState, 1)).data or {})
