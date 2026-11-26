import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select

from gramly_partners import media, telegram_media
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import Media, TelegramMedia
from gramly_partners.telegram import TelegramError


async def setup(app, monkeypatch):
    sessions, settings = app.state.sessions, app.state.settings
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    item = Media(id="cache-fixture", storage_key="fixture.mp4", size_bytes=3,
                 content_type="video/mp4", uploaded_by="fixture")
    async with sessions() as session, session.begin():
        session.add(item)
    download = AsyncMock(side_effect=lambda _settings, _media, file, **kwargs: file.write(b"abc"))
    monkeypatch.setattr(media, "download_video", download)
    return sessions, settings, keys, item, download


def sender():
    async def send(_token, method, payload, **kwargs):
        if method == "sendVideoNote":
            return {"message_id": 1, "video_note": {"file_id": "telegram-video-fixture"}}
        return {"message_id": 1, "photo": [{"file_id": "small", "width": 1, "height": 1},
                                          {"file_id": "telegram-photo-fixture", "width": 100, "height": 100}]}
    return SimpleNamespace(call=AsyncMock(side_effect=send))


@pytest.mark.parametrize("method", ["sendVideoNote", "sendPhoto", "editMessageMedia"])
async def test_cache_is_shared_encrypted_and_skips_storage_on_second_replica(app, monkeypatch, method):
    sessions, settings, keys, item, download = await setup(app, monkeypatch)
    payload = {"chat_id": 601, "protect_content": True, "caption": "caption", "parse_mode": "HTML"}
    first, second, allowed = sender(), sender(), AsyncMock(return_value=True)
    for telegram, path in [(first, "cold"), (second, "warm")]:
        result, actual = await telegram_media.cached_send(sessions, settings, telegram, keys, "bot-token", method,
                                                          payload, item, allowed)
        assert actual == path and result["message_id"] == 1
    assert download.await_count == 1 and allowed.await_count == 2
    call = second.call.await_args
    assert "video" not in call.kwargs
    fields = call.args[2]
    if method == "editMessageMedia":
        assert fields["media"] == {"type": "photo", "media": "telegram-photo-fixture", "caption": "caption", "parse_mode": "HTML"}
    else:
        assert fields["video_note" if method == "sendVideoNote" else "photo"].startswith("telegram-")
    async with sessions() as session:
        row = (await session.scalars(select(TelegramMedia))).one()
        assert "telegram-" not in row.file_id_ciphertext and "bot-token" not in row.scope
        assert keys.decrypt(row.file_id_ciphertext).startswith("telegram-")


async def test_token_environment_and_kind_do_not_share_cache(app, monkeypatch):
    sessions, settings, keys, item, download = await setup(app, monkeypatch)
    telegram, allowed = sender(), AsyncMock(return_value=True)
    for token, config, method in [("one", settings, "sendVideoNote"), ("two", settings, "sendVideoNote"),
                                  ("one", settings.model_copy(update={"telegram_test_environment": True}), "sendVideoNote"),
                                  ("one", settings, "sendPhoto")]:
        _, path = await telegram_media.cached_send(sessions, config, telegram, keys, token, method,
            {"chat_id": 1}, item, allowed)
        assert path == "cold"
    assert download.await_count == 4


async def test_invalid_id_falls_back_once_but_ambiguous_send_never_reuploads(app, monkeypatch):
    sessions, settings, keys, item, download = await setup(app, monkeypatch)
    telegram, allowed = sender(), AsyncMock(return_value=True)
    args = sessions, settings, telegram, keys, "token", "sendVideoNote", {"chat_id": 1}, item, allowed
    await telegram_media.cached_send(*args)
    original = telegram.call.side_effect
    telegram.call.side_effect = [TelegramError("telegram_file_invalid"), await original("token", "sendVideoNote", {})]
    assert (await telegram_media.cached_send(*args))[1] == "cold"
    assert download.await_count == 2
    telegram.call.reset_mock(side_effect=True)
    telegram.call.side_effect = TelegramError("telegram_transport", ambiguous=True)
    with pytest.raises(TelegramError) as caught:
        await telegram_media.cached_send(*args)
    assert caught.value.ambiguous and telegram.call.await_count == 1 and download.await_count == 2


async def test_cache_write_failure_does_not_repeat_success_and_rechecks_access(app, monkeypatch):
    sessions, settings, keys, item, download = await setup(app, monkeypatch)
    telegram, allowed = sender(), AsyncMock(return_value=True)
    args = sessions, settings, telegram, keys, "token", "sendVideoNote", {"chat_id": 1}, item, allowed
    monkeypatch.setattr(telegram_media, "insert", lambda *_args: (_ for _ in ()).throw(RuntimeError("fixture")))
    assert (await telegram_media.cached_send(*args))[0]["message_id"] == 1
    assert telegram.call.await_count == 1
    allowed.return_value = False
    assert (await telegram_media.cached_send(*args))[0] is None
    assert telegram.call.await_count == 1 and download.await_count == 2


async def test_existing_storage_client_is_reused_and_integrity_remains_enforced(monkeypatch):
    import hashlib

    import httpx
    data = b"abc"
    calls = []
    def reply(request):
        calls.append(request)
        return httpx.Response(200, content=data)
    settings = SimpleNamespace(media_max_bytes=100, s3_endpoint_url="https://storage.test", s3_bucket_name="fixture",
                               s3_access_key_id="fixture", s3_secret_access_key="fixture", s3_region_name="auto")
    item = Media(size_bytes=3, storage_key="/" + hashlib.sha256(data).hexdigest() + ".mp4")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        for _ in range(2):
            file = io.BytesIO()
            await media.download_video(settings, item, file, client=client)
            assert file.read() == data and not client.is_closed
    assert len(calls) == 2


async def test_pool_acquisition_measures_waiting_for_connection(app):
    engine = app.state.sessions.kw["bind"]
    labels = {"status": "success"}
    before = REGISTRY.get_sample_value("partners_db_acquire_seconds_sum", labels) or 0
    held = [await engine.connect() for _ in range(4)]
    async def acquire():
        async with engine.connect():
            pass
    waiting = asyncio.create_task(acquire())
    try:
        await asyncio.sleep(.05)
        assert not waiting.done()
        await held.pop().close()
        await waiting
    finally:
        for connection in held:
            await connection.close()
    after = REGISTRY.get_sample_value("partners_db_acquire_seconds_sum", labels)
    assert after - before >= .04


async def test_same_transport_latency_comparison(app, monkeypatch, tmp_path):
    import json
    import statistics
    import time
    sessions, settings, keys, item, download = await setup(app, monkeypatch)
    async def slow_download(_settings, _media, target, **kwargs):
        await asyncio.sleep(.05)
        target.write(b"abc")
    download.side_effect = slow_download
    async def provider(_token, method, payload, **kwargs):
        await asyncio.sleep(.15 if "video" in kwargs else .05)
        return {"message_id": 1, "video_note": {"file_id": "latency-fixture"}}
    telegram = SimpleNamespace(call=provider)
    allowed = AsyncMock(return_value=True)
    timings = {"reupload": [], "cached": []}
    for mode in timings:
        for n in range(12):
            token = str(n) if mode == "reupload" else "warm"
            start = time.perf_counter()
            await telegram_media.cached_send(sessions, settings, telegram, keys, token,
                "sendVideoNote", {"chat_id": 1}, item, allowed)
            elapsed = time.perf_counter() - start
            if mode == "reupload" or n > 0:
                timings[mode].append(elapsed)
    result = {k: {"n": len(v), "p50_s": statistics.median(v), "p95_s": sorted(v)[-1]} for k, v in timings.items()}
    assert result["cached"]["p50_s"] < result["reupload"]["p50_s"] * .6
    (tmp_path / "benchmark.json").write_text(json.dumps(result))
    print("MEDIA_BENCHMARK=" + json.dumps(result))


async def test_worker_uses_shared_cache_but_denies_customer_without_access(app, monkeypatch):
    import json

    from test_circles import catalog, context

    from gramly_partners import worker
    from gramly_partners.circles_models import ClipAccess, Customer
    from gramly_partners.models import Outbox

    sessions, settings, keys = context(app)
    clip_id, _, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        users = [Customer(telegram_id=n, is_test=True) for n in (601, 602, 603)]
        session.add_all(users)
        await session.flush()
        session.add_all([ClipAccess(customer_id=user.id, clip_id=clip_id) for user in users[:2]])
    download = AsyncMock(side_effect=lambda _settings, _media, file: file.write(b"video"))
    monkeypatch.setattr(media, "download_video", download)
    telegram = sender()
    for user in users:
        async with sessions() as session, session.begin():
            row = Outbox(chat_id=user.telegram_id, method="sendVideoNote", payload_ciphertext=keys.encrypt(json.dumps({
                "chat_id": user.telegram_id, "circles_clip_id": clip_id, "customer_id": user.id})))
            session.add(row)
        lease = await worker.claim(sessions, Outbox, 60, lane="media")
        assert lease[0] == row.id
        await worker.process_outbox(sessions, settings, telegram, keys, *lease)
        async with sessions() as session:
            assert (await session.get(Outbox, row.id)).status == ("cancelled" if user.telegram_id == 603 else "sent")
    assert download.await_count == 1 and telegram.call.await_count == 2


async def test_sql_hotpath_measurements(app):
    import json
    import time

    from sqlalchemy import event
    from test_circles import catalog, context, tap

    from gramly_partners.circles_bot import customer
    from gramly_partners.circles_models import ClipAccess
    from gramly_partners.models import utcnow

    sessions, settings, keys = context(app)
    settings.circles_direct_sales = True
    clip, _, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        for actor in range(610, 615):
            user = await customer(session, {"id": actor}, True, utcnow(), "", keyring=keys, direct=True)
            user.views = 5
            if actor == 614:
                session.add(ClipAccess(customer_id=user.id, clip_id=clip))
    engine = sessions.kw["bind"].sync_engine
    queries = []
    def query(*_args):
        queries.append(1)
    event.listen(engine, "after_cursor_execute", query)
    measurements = {}
    try:
        for actor, action, label in [(610, None, "start"), (611, "next", "next"), (612, "authors:0", "author"),
                                     (613, "profile", "profile"), (614, f"like:{clip}", "reaction")]:
            queries.clear()
            start = time.perf_counter()
            await tap(sessions, settings, keys, actor, action)
            measurements[label] = {"queries": len(queries), "handler_s": time.perf_counter()-start}
    finally:
        event.remove(engine, "after_cursor_execute", query)
    print("SQL_BENCHMARK=" + json.dumps(measurements))


@pytest.mark.parametrize("previous_method,expected", [("answerCallbackQuery", "sent"), ("sendMessage", "pending")])
async def test_callback_ack_does_not_delay_video_but_actual_messages_keep_the_limit(app, monkeypatch, previous_method, expected):
    import json

    from test_circles import catalog, context

    from gramly_partners import worker
    from gramly_partners.circles_models import ClipAccess, Customer
    from gramly_partners.models import Outbox, utcnow

    now = utcnow()
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    sessions, settings, keys = context(app)
    clip, _, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        user = Customer(telegram_id=601, is_test=True)
        session.add(user)
        await session.flush()
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
        session.add(Outbox(chat_id=601, method=previous_method, status="sent", sent_at=now, payload_ciphertext=keys.encrypt("{}")))
        row = Outbox(chat_id=601, method="sendVideoNote", due_at=now, payload_ciphertext=keys.encrypt(json.dumps({
            "customer_id": user.id, "circles_clip_id": clip, "chat_id": 601})))
        session.add(row)
    monkeypatch.setattr(media, "download_video", AsyncMock(side_effect=lambda _s, _m, file: file.write(b"video")))
    telegram = sender()
    lease = await worker.claim(sessions, Outbox, 60, lane="media")
    await worker.process_outbox(sessions, settings, telegram, keys, *lease)
    async with sessions() as session:
        assert (await session.get(Outbox, row.id)).status == expected
    assert telegram.call.await_count == (1 if expected == "sent" else 0)
