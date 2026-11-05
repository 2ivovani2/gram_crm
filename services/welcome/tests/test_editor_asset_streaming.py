from __future__ import annotations

import asyncio
import io
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

import gramly_welcome.setup_requests as setup_service
from gramly_welcome import editor_assets, setup_api


class Record:
    def __init__(self, state: SimpleNamespace, **values: object) -> None:
        self._state = state
        self._values = values

    def __getattr__(self, key: str) -> object:
        assert not self._state.expired, "ORM attribute accessed after rollback"
        return self._values[key]


def context(kind: str) -> SimpleNamespace:
    state = SimpleNamespace(expired=False)
    descriptor = {"storage_key": "editor/private/object", "mime_type": "image/png", "media_type": "photo"}
    owner = Record(state, id=17)
    asset = Record(state, owner_id=17, upload_status="ready", descriptor=descriptor, **descriptor)
    item = Record(state, id=23, status="in_work", payload_purged_at=None)
    session = SimpleNamespace(get=AsyncMock(return_value=asset), scalar=AsyncMock(return_value=asset))

    async def rollback() -> None:
        state.expired = True
        descriptor.clear()  # Streaming must retain only its detached plain metadata.

    session.rollback = AsyncMock(side_effect=rollback)
    return SimpleNamespace(kind=kind, state=state, descriptor=descriptor, asset=asset, item=item,
                           session=session, user=SimpleNamespace(auth=SimpleNamespace(owner=owner)),
                           settings=SimpleNamespace())


async def call(ctx: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> StreamingResponse:
    if ctx.kind == "owner_media":
        return await editor_assets.owner_asset(uuid.uuid4(), ctx.user, ctx.session, ctx.settings)
    if ctx.kind == "owner_attachment":
        return await editor_assets.owner_attachment(31, ctx.user, ctx.session, ctx.settings)
    authorized = AsyncMock(return_value=ctx.item)
    monkeypatch.setattr(setup_service, "authorized", authorized)
    if ctx.kind == "setup_media":
        response = await setup_api.media(23, uuid.uuid4(), ctx.user, ctx.session, ctx.settings)
    else:
        response = await setup_api.attachment(23, 31, ctx.user, ctx.session, ctx.settings)
    authorized.assert_awaited_once()
    assert isinstance(response, StreamingResponse)
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["owner_media", "owner_attachment", "setup_media", "setup_attachment"])
async def test_read_session_is_released_before_s3_opens_and_body_reads(
    kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = context(kind)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class Body(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert ctx.state.expired
            return super().read(size)

    body = Body(b"image-body")

    def get_object(**kwargs: object) -> dict[str, object]:
        assert ctx.state.expired
        assert kwargs == {"Bucket": "private", "Key": "editor/private/object"}
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3), "Test did not release the paused S3 open"
        return {"Body": body, "ETag": '"not-forwarded"'}

    def storage(settings: object) -> SimpleNamespace:
        assert ctx.state.expired  # Even client construction follows the DB release.
        return SimpleNamespace(bucket="private", client=SimpleNamespace(get_object=get_object))

    monkeypatch.setattr(editor_assets, "ObjectStorage", storage)
    task = asyncio.create_task(call(ctx, monkeypatch))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        ctx.session.rollback.assert_awaited_once()
        assert not task.done()
    finally:
        release.set()
    response = await task
    parts: list[bytes] = []
    async for part in response.body_iterator:
        assert isinstance(part, bytes)
        parts.append(part)
    assert b"".join(parts) == b"image-body"
    assert body.closed
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == "inline"
    assert "etag" not in response.headers
    assert "content-range" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["owner_media", "owner_attachment", "setup_media", "setup_attachment"])
async def test_s3_failure_remains_404_after_connection_release(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context(kind)

    def missing(**kwargs: object) -> None:
        assert ctx.state.expired
        raise OSError("mock missing object")

    monkeypatch.setattr(editor_assets, "ObjectStorage", lambda settings: SimpleNamespace(
        bucket="private", client=SimpleNamespace(get_object=missing)))
    with pytest.raises(HTTPException) as error:
        await call(ctx, monkeypatch)
    assert error.value.status_code == 404
    ctx.session.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_foreign_or_missing_owner_media_is_rejected_before_s3(missing: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context("owner_media")
    ctx.session.get.return_value = None if missing else Record(ctx.state, owner_id=99, upload_status="ready")
    monkeypatch.setattr(editor_assets, "ObjectStorage", lambda settings: pytest.fail("Unauthorized storage access"))
    with pytest.raises(HTTPException) as error:
        await call(ctx, monkeypatch)
    assert error.value.status_code == 404
    ctx.session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_attachment_ownership_filter_and_missing_attachment_404(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context("owner_attachment")
    ctx.session.scalar.return_value = None
    monkeypatch.setattr(editor_assets, "ObjectStorage", lambda settings: pytest.fail("Unauthorized storage access"))
    with pytest.raises(HTTPException) as error:
        await call(ctx, monkeypatch)
    assert error.value.status_code == 404
    statement = ctx.session.scalar.await_args.args[0]
    assert "managed_bot.owner_id" in str(statement)
    assert 17 in statement.compile().params.values()
    ctx.session.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["setup_media", "setup_attachment"])
@pytest.mark.parametrize("error_type,status_code", [(PermissionError, 403), (LookupError, 404)])
async def test_setup_authorization_errors_remain_unchanged(
    kind: str, error_type: type[Exception], status_code: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = context("setup_media")
    monkeypatch.setattr(setup_service, "authorized", AsyncMock(side_effect=error_type("mock access denied")))
    monkeypatch.setattr(editor_assets, "ObjectStorage", lambda settings: pytest.fail("Unauthorized storage access"))
    with pytest.raises(HTTPException) as error:
        await (setup_api.media(23, uuid.uuid4(), ctx.user, ctx.session, ctx.settings) if kind == "setup_media"
               else setup_api.attachment(23, 31, ctx.user, ctx.session, ctx.settings))
    assert error.value.status_code == status_code
    ctx.session.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type,disposition", [("photo", "inline"), ("document", "attachment")])
async def test_range_and_etag_requests_keep_existing_full_body_response(
    media_type: str, disposition: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = context("owner_media")
    ctx.descriptor["media_type"] = media_type
    body = io.BytesIO(b"whole-document")
    monkeypatch.setattr(editor_assets, "ObjectStorage", lambda settings: SimpleNamespace(
        bucket="private", client=SimpleNamespace(get_object=lambda **kwargs: {"Body": body, "ETag": '"mock"'})))
    app = FastAPI()

    @app.get("/asset")
    async def asset() -> StreamingResponse:
        return await call(ctx, monkeypatch)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/asset", headers={"Range": "bytes=0-2", "If-None-Match": '"mock"'})
    assert response.status_code == 200
    assert response.content == b"whole-document"
    assert response.headers["content-disposition"] == disposition
    assert "content-range" not in response.headers
    assert "etag" not in response.headers
