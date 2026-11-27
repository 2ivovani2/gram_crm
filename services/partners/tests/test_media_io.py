import asyncio
import io
import threading

import pytest
from fastapi import Request
from sqlalchemy import func, select

from gramly_partners import media
from gramly_partners.auth import AdminIdentity
from gramly_partners.models import AdminAudit, IdempotencyRecord, Media

HEADERS = {"X-authentik-username": "operator", "X-authentik-groups": "gramly-hello-admin",
           "X-Gramly-Partners-Admin-Secret": "test-admin-proxy-secret-only-00000001",
           "Origin": "https://hello-admin.gramly.tech", "X-Gramly-Admin-Request": "1",
           "Idempotency-Key": "media-io-phase-0001"}


def checked_out(app):
    return app.state.sessions.kw["bind"].sync_engine.pool.checkedout()


@pytest.fixture
def store(monkeypatch):
    class Storage:
        def __init__(self):
            self.objects, self.uploads, self.closed = {}, 0, False
        def upload_fileobj(self, file, bucket, key, ExtraArgs):
            self.objects[key] = file.read()
            self.uploads += 1
        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(self.objects[Key])}
        def close(self):
            self.closed = True
    value = Storage()
    async def validate(_path):
        pass
    monkeypatch.setattr(media, "storage", lambda _: value)
    monkeypatch.setattr(media, "validate_video", validate)
    return value


async def post(client, content=b"test-video", headers=None):
    return await client.post("/api/admin/v1/partners/media", files={"file": ("circle.mp4", content, "video/mp4")},
                             headers=headers or HEADERS)


async def test_upload_replay_conflict_and_exact_audit(client, app, store):
    first = await post(client)
    assert first.status_code == 200
    assert (await post(client)).json() == first.json()
    assert (await post(client, b"different-video")).status_code == 409
    assert store.uploads == 1
    async with app.state.sessions() as session:
        row = await session.get(Media, first.json()["id"])
        assert store.objects[row.storage_key] == b"test-video" and row.uploaded_by == "operator"
        receipt = await session.get(IdempotencyRecord, ("admin:operator", HEADERS["Idempotency-Key"]))
        assert receipt.response == first.json()
        audit = (await session.scalars(select(AdminAudit))).one()
        assert (audit.actor, audit.resource, audit.reason) == ("operator", "media", "Тестовое административное действие")


@pytest.mark.parametrize("same_payload", [False, True])
async def test_blocked_upload_holds_no_connection_and_conflicting_upload_cannot_replace_bytes(client, app, store, same_payload):
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = store.upload_fileobj
    entered = 0
    def upload(file, bucket, key, ExtraArgs):
        nonlocal entered
        entered += 1
        if entered == 2:
            loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        original(file, bucket, key, ExtraArgs)
    store.upload_fileobj = upload
    first = asyncio.create_task(post(client, b"first-video"))
    second = asyncio.create_task(post(client, b"first-video" if same_payload else b"second-video"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert checked_out(app) == 0
    finally:
        release.set()
    responses = await asyncio.gather(first, second)
    assert sorted(response.status_code for response in responses) == ([200, 200] if same_payload else [200, 409])
    if same_payload:
        assert responses[0].json() == responses[1].json()
    winner = next(response.json() for response in responses if response.status_code == 200)
    async with app.state.sessions() as session:
        row = await session.get(Media, winner["id"])
        assert store.objects[row.storage_key] in {b"first-video", b"second-video"}
        assert await session.scalar(select(func.count()).select_from(Media)) == 1
        assert await session.scalar(select(func.count()).select_from(AdminAudit)) == 1
    # A conflicting losing hash is unreferenced; accepted bytes are never overwritten/deleted.
    assert len(store.objects) == (1 if same_payload else 2)


@pytest.mark.parametrize("phase", ["upload", "commit"])
async def test_unknown_outcome_replays_without_duplicate_media_or_audit(client, app, store, monkeypatch, phase):
    if phase == "commit":
        mutate = media.mutate
        async def unknown(*args, **kwargs):
            await mutate(*args, **kwargs)
            raise ConnectionError("commit acknowledgement lost")
        monkeypatch.setattr(media, "mutate", unknown)
    else:
        upload = store.upload_fileobj
        def unknown(*args, **kwargs):
            upload(*args, **kwargs)
            if store.uploads == 1:
                raise ConnectionError("upload acknowledgement lost")
        store.upload_fileobj = unknown
    assert (await post(client)).status_code == 503
    replay = await post(client)
    assert replay.status_code == 200 and store.uploads == (1 if phase == "commit" else 2)
    assert len(store.objects) == 1
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AdminAudit)) == 1
        assert await session.scalar(select(func.count()).select_from(Media)) == 1
        assert await session.get(Media, replay.json()["id"])


async def test_upload_cancel_drains_before_closing_file_or_client(client, app, store):
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    def upload(file, bucket, key, ExtraArgs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        assert not file.closed and not store.closed
        assert checked_out(app) == 0
        store.objects[key] = file.read()
    store.upload_fileobj = upload
    task = asyncio.create_task(post(client))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    await asyncio.sleep(0)
    assert not store.closed and not task.done()
    task.cancel()
    await asyncio.sleep(0)
    assert not store.closed and not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.closed
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Media)) == 0


@pytest.mark.parametrize("phase", ["get", "read"])
async def test_preview_cancel_drains_s3_and_closes_body_with_no_connection(client, app, store, phase):
    async with app.state.sessions() as session:
        session.add(Media(id="media-preview-io", storage_key="preview-key", size_bytes=4, uploaded_by="operator"))
        await session.commit()
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    class Body(io.BytesIO):
        def read(self, *args):
            if phase == "read":
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
                assert not self.closed and not store.closed
            assert checked_out(app) == 0
            return super().read(*args)
    body = Body(b"test")
    def get_object(**kwargs):
        if phase == "get":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        assert checked_out(app) == 0
        return {"Body": body}
    store.get_object = get_object
    task = asyncio.create_task(client.get("/api/admin/v1/partners/media/media-preview-io", headers=HEADERS))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert checked_out(app) == 0
        task.cancel()
        await asyncio.sleep(0)
        assert not body.closed and not store.closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert body.closed and store.closed


async def test_preview_iterator_close_and_unstarted_stream_background_cleanup(app, store):
    async with app.state.sessions() as session:
        session.add(Media(id="media-preview-io", storage_key="preview-key", size_bytes=4, uploaded_by="operator"))
        await session.commit()
    bodies = []
    def get_object(**kwargs):
        body = io.BytesIO(b"test")
        bodies.append(body)
        assert checked_out(app) == 0
        return {"Body": body}
    store.get_object = get_object
    async with app.state.sessions() as session:
        response = await media.preview("media-preview-io", AdminIdentity("operator"), session, app.state.settings,
                                       Request({"type": "http", "method": "GET", "headers": []}))
        assert checked_out(app) == 0
        assert await anext(response.body_iterator) == b"test"
        await response.body_iterator.aclose()
        assert bodies[-1].closed
        await response.background()
        store.closed = False
        response = await media.preview("media-preview-io", AdminIdentity("operator"), session, app.state.settings,
                                       Request({"type": "http", "method": "GET", "headers": []}))
        await response.background()
        assert bodies[-1].closed and store.closed
