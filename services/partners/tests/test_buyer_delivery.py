"""Real HTTP serialization with mock transports and an isolated delivery database."""
import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_buyer import add_bundle, inbound, paid_order

from gramly_partners import bot as bot_module
from gramly_partners import buyer, media, worker
from gramly_partners.buyer_models import BuyerGrant
from gramly_partners.buyer_notifications import BuyerNotificationState
from gramly_partners.config import Settings
from gramly_partners.content_models import ContentCycle
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import (
    Base,
    CatalogItem,
    ManagedBot,
    Media,
    Outbox,
    Owner,
    Program,
    ProgramAssignment,
    StartEvent,
    utcnow,
)
from gramly_partners.payment_models import FinanceSettings
from gramly_partners.telegram import Telegram, TelegramError

HTTP_CLIENT = httpx.AsyncClient
VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"synthetic-circle" * 8
DIGEST = hashlib.sha256(VIDEO).hexdigest()


@pytest.fixture
def delivery_url():
    url = os.environ.get("PARTNERS_DELIVERY_TEST_DATABASE_URL") or os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if not url or urlsplit(url).path != "/gramly_partners_delivery_test":
        pytest.skip("Dedicated gramly_partners_delivery_test required")
    parsed = urlsplit(url)
    assert parsed.hostname in {"127.0.0.1", "localhost", "postgres"}
    assert parsed.port == 5432 if parsed.hostname == "postgres" else parsed.port is not None and 0 < parsed.port < 65536
    return url


async def test_upgrade_matches_models_and_preserves_notice_constraints(delivery_url):
    engine = create_async_engine(delivery_url)
    async with engine.begin() as connection:
        await connection.execute(text("DROP SCHEMA public CASCADE"))
        await connection.execute(text("CREATE SCHEMA public"))
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PARTNERS_DATABASE_URL": delivery_url}
    for args in (("upgrade", "head"), ("check",)):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=root, env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM partners_alembic_version")) == 1
        answer = await connection.scalar(text("SELECT answer FROM partners_faq WHERE question='Настоящие ли платежи?'"))
        assert answer and "Crypto Pay" in answer and "Stars" not in answer
        names = set((await connection.execute(text("SELECT conname FROM pg_constraint WHERE conrelid='partners_outbox'::regclass"))).scalars())
        assert {"partners_outbox_notice_generation", "partners_outbox_notice_pair", "partners_outbox_notice_state_fk"} <= names
    sessions = async_sessionmaker(engine)
    with pytest.raises(IntegrityError) as caught:
        async with sessions() as session, session.begin():
            session.add(Outbox(chat_id=303, notification_generation=1, payload_ciphertext="fixture"))
            await session.flush()
    assert caught.value.orig.sqlstate == "23514" and "partners_outbox_notice_pair" in str(caught.value.orig)
    await engine.dispose()


@pytest_asyncio.fixture
async def store(delivery_url):
    settings = Settings(database_url=delivery_url, interface_bot_token="fake-owner-token", pilot_owner_ids=[101],
        token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}), payment_environment="live",
        stars_enabled=True, crypto_pay_enabled=True, crypto_pay_api_base_url="https://pay.crypt.bot",
        crypto_pay_api_token="fake-crypto-token", payment_support_username="test_support",
        payment_terms_url="https://example.test/terms", s3_endpoint_url="https://s3.test",
        s3_access_key_id="test-access", s3_secret_access_key="test-secret", s3_bucket_name="private bucket")
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    engine = create_async_engine(delivery_url, pool_size=4, max_overflow=0)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=1, telegram_id=101), Program(id=1, slug="circles", name="Кружки", is_available=True)])
        await session.flush()
        session.add(ManagedBot(id=1, owner_id=1, telegram_id=777777, program_id=1, status="active",
                               token_ciphertext=keys.encrypt("original-client-token")))
        await session.flush()
        session.add(ProgramAssignment(id=1, bot_id=1, program_id=1))
        session.add(FinanceSettings(id=1, stars_usd_rate="0.013"))
        await session.flush()
        session.add(ContentCycle(id=1, instance_id=1, cycle_key="activation", boundary_at=utcnow(), target=15))
        await session.flush()
        await add_bundle(session, 1)
        value = await session.get(Media, "00000000-0000-0000-0000-000000000001")
        value.size_bytes, value.storage_key = len(VIDEO), f"partners/media/my clip/{DIGEST}.mp4"
    yield settings, keys, sessions
    await engine.dispose()


def s3_client(monkeypatch, handler):
    configs = []
    def factory(**kwargs):
        configs.append(kwargs)
        return HTTP_CLIENT(transport=httpx.MockTransport(handler), **kwargs)
    monkeypatch.setattr(media.httpx, "AsyncClient", factory)
    return configs


async def ready_media(store):
    settings, keys, sessions = store
    await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        await session.execute(update(Outbox).where(Outbox.method == "sendMessage").values(
            status="sent", sent_at=utcnow() - timedelta(seconds=2)))
    item = await worker.claim(sessions, Outbox, 60, lane="media")
    assert item
    return item


async def test_signed_s3_bytes_reach_actual_multipart_and_use_refreshed_token(store, monkeypatch):
    settings, keys, sessions = store
    item = await ready_media(store)
    storage_calls, telegram_calls = [], []
    async def storage(request):
        storage_calls.append(request)
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-access/")
        assert "x-amz-date" in request.headers
        assert b"/private%20bucket/partners/media/my%20clip/" in request.url.raw_path
        async with sessions() as session, session.begin():
            (await session.get(ManagedBot, 1)).token_ciphertext = keys.encrypt("rotated-client-token")
        return httpx.Response(200, content=VIDEO)
    configs = s3_client(monkeypatch, storage)
    async def telegram(request):
        telegram_calls.append(request)
        assert request.url.path == "/botrotated-client-token/sendVideoNote"
        body = await request.aread()
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + request.headers["content-type"].encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
        parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        assert set(parts) == {"chat_id", "protect_content", "video_note"}
        assert parts["chat_id"].get_payload(decode=True) == b"303"
        assert parts["protect_content"].get_payload(decode=True) == b"true"
        assert parts["video_note"].get_content_type() == "video/mp4"
        assert parts["video_note"].get_payload(decode=True) == VIDEO
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        await worker.process_outbox(sessions, settings, Telegram(client), keys, *item)
        await worker.process_outbox(sessions, settings, Telegram(client), keys, *item)
    assert len(storage_calls) == len(telegram_calls) == 1
    assert configs[0]["follow_redirects"] is False and configs[0]["trust_env"] is False
    async with sessions() as session:
        row = await session.get(Outbox, item[0])
        assert row.status == "sent" and row.lease_token is None and row.lease_until is None
        assert keys.decrypt(row.payload_ciphertext) == "{}"


@pytest.mark.parametrize("change", ["archive", "pause", "detach", "version", "instance", "grant"])
async def test_download_yield_rechecks_access_before_telegram(store, monkeypatch, change):
    settings, keys, sessions = store
    item = await ready_media(store)
    async def storage(request):
        async with sessions() as session, session.begin():
            if change == "archive":
                (await session.get(CatalogItem, 1)).state = "archived"
            elif change in {"pause", "detach"}:
                (await session.get(ManagedBot, 1)).status = "paused" if change == "pause" else "detached"
            elif change == "version":
                (await session.get(CatalogItem, 1)).publication_version = 2
            elif change == "instance":
                (await session.get(ProgramAssignment, 1)).ended_at = utcnow()
                session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
            else:
                (await session.scalar(select(BuyerGrant))).revoked_at = utcnow()
        return httpx.Response(200, content=VIDEO)
    s3_client(monkeypatch, storage)
    calls = []
    def telegram(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": True})
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        await worker.process_outbox(sessions, settings, Telegram(client), keys, *item)
    assert calls == []
    async with sessions() as session:
        row = await session.get(Outbox, item[0])
        assert row.status == "cancelled" and row.lease_token is None and row.lease_until is None
        assert keys.decrypt(row.payload_ciphertext) == "{}"


async def test_video_unknown_send_and_expired_lease_never_replay(store, monkeypatch):
    settings, keys, sessions = store
    item = await ready_media(store)
    storage_calls, telegram_calls = [], []
    def storage(request):
        storage_calls.append(request)
        return httpx.Response(200, content=VIDEO)
    def telegram(request):
        telegram_calls.append(request)
        raise httpx.ReadTimeout("outcome unknown", request=request)
    s3_client(monkeypatch, storage)
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        transport = Telegram(client)
        with pytest.raises(TelegramError) as caught:
            await worker.process_outbox(sessions, settings, transport, keys, *item)
        assert caught.value.ambiguous
        await worker.retry(sessions, Outbox, *item, caught.value, settings, keys)
        await worker.process_outbox(sessions, settings, transport, keys, *item)
    assert len(storage_calls) == len(telegram_calls) == 1
    assert await worker.claim(sessions, Outbox, 60, lane="media") is None
    async with sessions() as session, session.begin():
        assert (await session.get(Outbox, item[0])).status == "unknown"
        session.add(Outbox(bot_id=1, chat_id=404, method="sendVideoNote", status="processing", lease_token="expired",
            lease_until=utcnow() - timedelta(seconds=1), payload_ciphertext=keys.encrypt("{}")))
    assert await worker.claim(sessions, Outbox, 60, lane="media") is None
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.chat_id == 404))
        assert row.status == "unknown" and row.last_error_code == "send_outcome_unknown"


async def test_locked_expired_video_does_not_block_precheckout_or_owner_claims(store):
    settings, keys, sessions = store
    async with sessions() as session, session.begin():
        expired = Outbox(bot_id=1, chat_id=303, method="sendVideoNote", status="processing", lease_token="stale",
            lease_until=utcnow() - timedelta(seconds=1), payload_ciphertext=keys.encrypt("{}"))
        payment = Outbox(chat_id=999, method="answerPreCheckoutQuery", payload_ciphertext=keys.encrypt("{}"))
        owner = Outbox(chat_id=101, payload_ciphertext=keys.encrypt("{}"))
        session.add_all([expired, payment, owner])
    async with sessions() as locked, locked.begin():
        await locked.scalar(select(Outbox).where(Outbox.id == expired.id).with_for_update())
        # This timeout detects waiting for the held lock, not a throughput or latency target.
        claimed_payment = await asyncio.wait_for(worker.claim(sessions, Outbox, 60, lane="payment"), 0.5)
        assert claimed_payment and claimed_payment[0] == payment.id
        claimed_owner = await asyncio.wait_for(worker.claim(sessions, Outbox, 60, lane="reply"), 0.5)
        assert claimed_owner and claimed_owner[0] == owner.id
        assert (await locked.get(Outbox, expired.id)).status == "processing"
    assert await worker.claim(sessions, Outbox, 60, lane="media") is None
    async with sessions() as session:
        row = await session.get(Outbox, expired.id)
        assert row.status == "unknown" and row.last_error_code == "send_outcome_unknown"
        assert row.lease_token is None and row.lease_until is None
    calls = []
    def telegram(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": True})
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        await worker.process_outbox(sessions, settings, Telegram(client), keys, expired.id, "stale")
    assert calls == []
    assert await worker.claim(sessions, Outbox, 60, lane="media") is None


@pytest.mark.parametrize("method", ["sendMessage", "sendPhoto", "sendVideoNote"])
async def test_expired_send_overflow_never_replays_and_pending_control_work_survives(store, method):
    settings, keys, sessions = store
    async with sessions() as session, session.begin():
        expired = [Outbox(chat_id=303, method=method, status="processing", lease_token=f"expired-{number}",
            lease_until=utcnow() - timedelta(seconds=1), payload_ciphertext=keys.encrypt("{}"))
            for number in range(101)]
        session.add_all(expired)
    lane = "media" if method == "sendVideoNote" else "reply"
    assert await worker.claim(sessions, Outbox, 60, lane=lane) is None
    async with sessions() as session:
        counts = dict((await session.execute(select(Outbox.status, func.count()).group_by(Outbox.status))).all())
        assert counts == {"unknown": 100, "processing": 1}
    assert await worker.claim(sessions, Outbox, 60, lane=lane) is None
    async with sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "unknown")) == 101
        fresh = Outbox(chat_id=201, payload_ciphertext=keys.encrypt('{"chat_id":201,"text":"fresh"}'))
        control = Outbox(chat_id=999, method="answerCallbackQuery", status="processing", lease_token="control-old",
            lease_until=utcnow() - timedelta(seconds=1), payload_ciphertext=keys.encrypt('{"callback_query_id":"control"}'))
        session.add_all([fresh, control])
    claimed_fresh = await worker.claim(sessions, Outbox, 60, lane="reply")
    assert claimed_fresh and claimed_fresh[0] == fresh.id
    claimed_control = await worker.claim(sessions, Outbox, 60, lane="reply")
    assert claimed_control and claimed_control[0] == control.id and claimed_control[1] != "control-old"
    calls = []
    def telegram(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": True})
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        await worker.process_outbox(sessions, settings, Telegram(client), keys, expired[0].id, "expired-0")
    assert calls == []


async def test_video_fifo_blocks_same_chat_only(store):
    _, keys, sessions = store
    async with sessions() as session, session.begin():
        video = Outbox(bot_id=1, chat_id=303, method="sendVideoNote", payload_ciphertext=keys.encrypt("{}"))
        session.add(video)
        await session.flush()
        session.add(Outbox(bot_id=1, chat_id=303, payload_ciphertext=keys.encrypt("{}")))
        session.add(Outbox(chat_id=101, payload_ciphertext=keys.encrypt("{}")))
    normal = await worker.claim(sessions, Outbox, 60, lane="reply")
    async with sessions() as session:
        assert (await session.get(Outbox, normal[0])).chat_id == 101
    assert await worker.claim(sessions, Outbox, 60, lane="normal") is None
    assert (await worker.claim(sessions, Outbox, 60, lane="media"))[0] == video.id


async def test_background_pressure_pauses_reminders_but_keeps_required_media_and_owner(store):
    settings, keys, sessions = store
    async with sessions() as session, session.begin():
        state = BuyerNotificationState(bot_id=1, instance_id=1, telegram_user_id=404, is_test=False,
            generation=1, opted_out=False, last_activity_at=utcnow())
        session.add(state)
        await session.flush()
        session.add_all([
            Outbox(bot_id=1, chat_id=303, method="sendVideoNote", payload_ciphertext=keys.encrypt("{}")),
            Outbox(bot_id=1, chat_id=404, notification_state_id=state.id, notification_generation=1,
                   payload_ciphertext=keys.encrypt("{}")),
            Outbox(chat_id=101, payload_ciphertext=keys.encrypt('{"chat_id":101,"text":"owner"}')),
            Outbox(chat_id=999, method="answerPreCheckoutQuery",
                   payload_ciphertext=keys.encrypt('{"pre_checkout_query_id":"query","ok":true}')),
        ])
    calls = []
    def telegram(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"ok": True, "result": True})
    async with HTTP_CLIENT(transport=httpx.MockTransport(telegram)) as client:
        for lane in ("payment", "reply"):
            item = await worker.claim(sessions, Outbox, 60, lane=lane, background_paused=True)
            assert item
            await worker.process_outbox(sessions, settings, Telegram(client), keys, *item)
    assert calls == ["answerPreCheckoutQuery", "sendMessage"]
    assert await worker.claim(sessions, Outbox, 60, lane="media", background_paused=True)
    assert await worker.claim(sessions, Outbox, 60, lane="normal", background_paused=True) is None
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "pending")) == 1


@pytest.mark.parametrize("private", [False, True])
async def test_actual_client_event_preserves_start_and_blocks_nonprivate_callbacks(store, private):
    settings, keys, sessions = store
    event, update_payload = inbound("/start" if private else "buyer:catalog", chat_type="private" if private else "group")
    event.created_at = utcnow()
    async with sessions() as session, session.begin():
        await bot_module.client_event(session, settings, keys, event, update_payload)
        assert await session.scalar(select(func.count()).select_from(StartEvent)) == int(private)
        assert await session.scalar(select(func.count()).select_from(BuyerNotificationState)) == int(private)
        rows = list(await session.scalars(select(Outbox)))
        assert len(rows) == int(private)
        if private:
            value = json.loads(keys.decrypt(rows[0].payload_ciphertext))
            assert "buyer:catalog" in json.dumps(value) and "сценарии программы пока не запущены" not in value["text"]


@pytest.mark.parametrize("chat_type,chat_id", [("group", 303), ("private", 404)])
async def test_nonprivate_legacy_pay_callback_produces_no_acknowledgement(store, chat_type, chat_id):
    settings, keys, sessions = store
    event, value = inbound("buyer:catalog", chat_type=chat_type, chat_id=chat_id)
    event.created_at = utcnow()
    value["callback_query"]["data"] = "pay:missing-order"
    async with sessions() as session, session.begin():
        await bot_module.client_event(session, settings, keys, event, value)
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0
        assert await session.scalar(select(func.count()).select_from(BuyerNotificationState)) == 0


@pytest.mark.parametrize("case,code", [("oversized", "media_size_invalid"), ("truncated", "media_integrity_invalid"),
                                      ("digest", "media_integrity_invalid"), ("redirect", "media_unavailable"),
                                      ("transport", "media_unavailable")])
async def test_signed_download_is_bounded_and_rejects_bad_objects(monkeypatch, case, code):
    settings = Settings(s3_endpoint_url="https://s3.test", s3_access_key_id="test-access", s3_secret_access_key="test-secret")
    value = Media(id="00000000-0000-0000-0000-000000000001", storage_key=f"partners/media/{DIGEST}.mp4", size_bytes=len(VIDEO))
    calls = []
    def storage(request):
        calls.append(request)
        if case == "transport":
            raise httpx.ReadTimeout("signed object unavailable", request=request)
        if case == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.test/object"})
        content = VIDEO + b"extra" if case == "oversized" else VIDEO[:-1] if case == "truncated" else b"x" * len(VIDEO)
        return httpx.Response(200, content=content)
    s3_client(monkeypatch, storage)
    target = io.BytesIO()
    with pytest.raises(TelegramError) as caught:
        await media.download_video(settings, value, target)
    assert caught.value.code == code and len(calls) == 1
    assert len(target.getvalue()) <= value.size_bytes
