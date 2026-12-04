import asyncio
import json
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import func, select
from test_circles_bulk_contract import CLIPS, priced_row
from test_circles_bulk_contract import bulk_api as _bulk_api

from gramly_partners import auth, media
from gramly_partners.circles_models import Clip
from gramly_partners.media_framing import CLEANUP_SCOPE, cleanup_cancelled_media
from gramly_partners.models import IdempotencyRecord, Media

bulk_api = _bulk_api
ROOT = "/api/admin/v1/partners/media"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_framing_validates_rotation_and_bounds(rotation):
    value = {"x": .3, "y": .8, "zoom": 2, "rotation": rotation, "mode": "manual",
             "bounds": {"x": .1, "y": .2, "width": .8, "height": .6}}
    assert media.circle_crop(json.dumps(value)) == value
    assert "fps=30" in media.crop_filter(value)
    for invalid in ({**value, "rotation": 360}, {**value, "rotation": True},
                    {**value, "bounds": {"x": .9, "y": 0, "width": .2, "height": 1}}):
        with pytest.raises(media.HTTPException):
            media.circle_crop(json.dumps(invalid))


async def test_cancel_before_clip_save_blocks_creation_and_replay(app, bulk_api):
    client, base = bulk_api
    key = "cancelled-clip-save-01"
    cancelled = await client.post(f"{ROOT}/circle-uploads/{key}/cancel", json={"upload_key": "upload-before-cancel"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    result = await client.post(CLIPS, json=priced_row(base), headers={"Idempotency-Key": key})
    assert result.status_code == 409 and "отменена" in result.text
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Clip)) == 0
        assert await session.get(Media, base["media_id"])  # Unrelated uploaded file survives.


async def test_cancel_and_commit_race_preserves_saved_clip_and_never_duplicates(app, bulk_api):
    client, base = bulk_api
    key = "racing-clip-save-0001"
    created, cancelled = await asyncio.gather(
        client.post(CLIPS, json=priced_row(base), headers={"Idempotency-Key": key}),
        client.post(f"{ROOT}/circle-uploads/{key}/cancel", json={"upload_key": "racing-upload-key-01"}))
    assert cancelled.status_code == 200, cancelled.text
    replay = await client.post(CLIPS, json=priced_row(base), headers={"Idempotency-Key": key})
    async with app.state.sessions() as session:
        count = await session.scalar(select(func.count()).select_from(Clip))
    if created.status_code == 200:
        assert cancelled.json() == {"status": "saved", "clip_id": created.json()["id"]}
        assert replay.json() == created.json() and count == 1
    else:
        assert created.status_code == replay.status_code == 409 and count == 0


async def test_cancel_staged_master_cleanup_is_bounded_and_protects_committed_media(app, bulk_api, monkeypatch):
    client, _ = bulk_api
    upload_key, save_key = "cleanup-upload-key-01", "cleanup-save-key-01"
    media_id = str(uuid5(NAMESPACE_URL, json.dumps(["admin:operator", upload_key], separators=(",", ":"))))
    async with app.state.sessions() as session, session.begin():
        session.add(Media(id="raw-master", storage_key="original", size_bytes=1, content_type="video/mp4", uploaded_by="operator"))
        await session.flush()
        session.add(Media(id=media_id, source_media_id="raw-master", storage_key="processed", size_bytes=1,
                          content_type="video/mp4", uploaded_by="operator"))
    response = await client.post(f"{ROOT}/circle-uploads/{save_key}/cancel", json={"upload_key": upload_key})
    assert response.status_code == 200
    removed = []
    class Storage:
        def delete_objects(self, Bucket, Delete):
            removed.extend(item["Key"] for item in Delete["Objects"])
            return {}
        def close(self):
            pass
    monkeypatch.setattr(media, "storage", lambda _: Storage())
    await cleanup_cancelled_media(app.state.sessions, app.state.settings)
    async with app.state.sessions() as session:
        assert await session.get(Media, media_id) is None
        assert await session.get(Media, "raw-master") is None
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord).where(
            IdempotencyRecord.scope == CLEANUP_SCOPE)) == 0
    assert set(removed) == {"original", "processed"}


async def test_reframe_published_clip_reuses_master_and_preserves_settings_access(app, bulk_api, monkeypatch):
    client, base = bulk_api
    created = (await client.post(CLIPS, json={**priced_row(base), "status": "published"})).json()
    clip_id = created["id"]
    url = f"{ROOT}/circles/{clip_id}/framing"
    original = await client.get(url)
    assert original.status_code == 200 and original.json()["legacy_source"] is True
    sources = []
    async def download(settings, source, handle, **kwargs):
        sources.append(source.id)
        handle.write(b"synthetic-original")
        handle.seek(0)
    async def normalize(source, output, size, limit, crop):
        with open(output, "wb") as handle:
            handle.write(b"synthetic-processed")
        return True, 1, False
    class Storage:
        def upload_fileobj(self, *args, **kwargs):
            pass
        def close(self):
            pass
    monkeypatch.setattr(media, "download_video", download)
    monkeypatch.setattr(media, "normalize_circle", normalize)
    monkeypatch.setattr(media, "storage", lambda _: Storage())
    body = {"expected_media_id": base["media_id"], "crop": {"x": .5, "y": .5, "zoom": 2, "rotation": 90}}
    first = await client.put(url, json=body, headers={"Idempotency-Key": "reframe-version-one"})
    assert first.status_code == 200, first.text
    assert (await client.put(url, json=body, headers={"Idempotency-Key": "reframe-version-one"})).json() == first.json()
    stale = await client.put(url, json=body, headers={"Idempotency-Key": "reframe-stale-version"})
    assert stale.status_code == 409
    second = await client.put(url, json={**body, "expected_media_id": first.json()["id"]},
                              headers={"Idempotency-Key": "reframe-version-two"})
    assert second.status_code == 200, second.text
    assert sources == [base["media_id"], base["media_id"]]
    async with app.state.sessions() as session:
        clip = await session.get(Clip, clip_id)
        assert clip.media_id == second.json()["id"] and clip.published_at is not None
        for key in ("author_id", "title", "price_cents", "stars_price", "rub_price_cents", "sort_order", "rich_text"):
            assert getattr(clip, key) == created[key]
        final = await session.get(Media, clip.media_id)
        assert final.source_media_id == base["media_id"]
        assert await session.get(Media, first.json()["id"]) is not None


async def test_reframe_error_preserves_old_published_video_and_draft(app, bulk_api, monkeypatch):
    client, base = bulk_api
    created = (await client.post(CLIPS, json={**priced_row(base), "status": "published"})).json()
    async def failed(*args, **kwargs):
        raise media.HTTPException(503, "Исходник временно недоступен")
    monkeypatch.setattr(media, "download_video", failed)
    response = await client.put(f"{ROOT}/circles/{created['id']}/framing", headers={"Idempotency-Key": "reframe-source-error"},
        json={"expected_media_id": base["media_id"], "crop": {"x": .5, "y": .5, "zoom": 2}})
    assert response.status_code == 503
    async with app.state.sessions() as session:
        assert (await session.get(Clip, created["id"])).media_id == base["media_id"]


async def test_framing_routes_enforce_actual_permissions(app, bulk_api, monkeypatch):
    client, base = bulk_api
    created = (await client.post(CLIPS, json=base)).json()
    async def viewer(*args):
        return auth.AdminIdentity("viewer", permissions=frozenset({"content.view"}))
    monkeypatch.setattr(auth, "sso_identity", viewer)
    url = f"{ROOT}/circles/{created['id']}/framing"
    assert (await client.get(url)).status_code == 200
    assert (await client.put(url, json={"expected_media_id": base["media_id"], "crop": {"x": .5, "y": .5, "zoom": 1}})).status_code == 403
    assert (await client.post(f"{ROOT}/circle-uploads/permission-save-key/cancel", json={"upload_key": "permission-upload-key"})).status_code == 403


async def test_cancel_during_upload_prevents_media_commit_and_queues_both_temporary_objects(client, app, monkeypatch):
    import threading

    from test_media import admin
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    async def bounds(_):
        return None
    async def normalize(*args, **kwargs):
        return False, 1, False
    class Storage:
        calls = 0
        def upload_fileobj(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
        def close(self):
            pass
    monkeypatch.setattr(media, 'content_bounds', bounds)
    monkeypatch.setattr(media, 'normalize_circle', normalize)
    monkeypatch.setattr(media, 'storage', lambda _: Storage())
    headers = {**admin('cancel-inflight-upload'), 'X-Circles-Save-Key': 'cancel-inflight-save'}
    uploading = asyncio.create_task(client.post(ROOT+'?kind=circle', headers=headers,
        files={'file': ('test.mp4', b'synthetic-only', 'video/mp4')}))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        result = await client.post(ROOT+'/circle-uploads/cancel-inflight-save/cancel',
            headers=admin('cancel-inflight-request'), json={'upload_key': 'cancel-inflight-upload'})
        assert result.status_code == 200 and result.json()['status'] == 'cancelled'
    finally:
        release.set()
    response = await uploading
    assert response.status_code == 409, response.text
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Media)) == 0
        records = list(await session.scalars(select(IdempotencyRecord).where(IdempotencyRecord.scope == CLEANUP_SCOPE)))
        assert len(records) == 1 and len(records[0].response['keys']) == 2
