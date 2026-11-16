import asyncio
import io
import shutil
import subprocess

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from gramly_partners import media
from gramly_partners.models import Media


def admin(key="upload-video-0001"):
    return {"X-authentik-username": "operator", "X-authentik-groups": "gramly-hello-admin",
            "X-Gramly-Partners-Admin-Secret": "test-admin-proxy-secret-only-00000001",
            "Origin": "https://hello-admin.gramly.tech", "X-Gramly-Admin-Request": "1",
            "Idempotency-Key": key}


@pytest.fixture
def clip(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe are required in the Partners image")
    path = tmp_path / "circle.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=purple:s=64x64:r=2:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)
    return path


async def test_probe_accepts_real_mp4_and_rejects_only_magic_header(clip, tmp_path):
    await media.validate_video(str(clip))
    forged = tmp_path / "not-video.mp4"
    forged.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 100)
    with pytest.raises(HTTPException) as error:
        await media.validate_video(str(forged))
    assert error.value.status_code == 422


async def test_upload_idempotency_preview_and_key_ownership(client, app, clip, monkeypatch):
    class Storage:
        objects = {}
        uploads = 0

        def upload_fileobj(self, file, bucket, key, ExtraArgs):
            self.objects[key] = file.read()
            self.uploads += 1

        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(self.objects[Key])}

        def close(self):
            pass

    storage = Storage()
    monkeypatch.setattr(media, "storage", lambda _: storage)
    payload = {"file": ("circle.mp4", clip.read_bytes(), "video/mp4")}
    first = await client.post("/api/admin/v1/partners/media", files=payload, headers=admin())
    assert first.status_code == 200, first.text
    replay = await client.post("/api/admin/v1/partners/media", files=payload, headers=admin())
    assert replay.json() == first.json() and storage.uploads == 1
    item = first.json()
    assert "storage_key" not in item
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Media.id))) == 1
        record = await session.get(Media, item["id"])
        assert record.storage_key.startswith("partners/catalog/")
        assert not record.storage_key.startswith("catalog/uploads/")
    assert (await client.get(item["preview_url"])).status_code == 403
    preview = await client.get(item["preview_url"], headers=admin())
    assert preview.status_code == 200
    assert preview.content == clip.read_bytes()
    assert preview.headers["cache-control"] == "no-store"
    assert (await client.get("/api/admin/v1/partners/media/../../catalog/uploads/fake", headers=admin())).status_code != 200
    created = await client.post("/api/admin/v1/partners/catalog", json={
        "title": "Кружок <без HTML>", "media_id": item["id"], "sort_order": 1}, headers=admin("catalog-create-0001"))
    assert created.status_code == 200 and created.json()["state"] == "draft"
    assert created.json()["title"] == "Кружок <без HTML>"
    missing = await client.post("/api/admin/v1/partners/catalog", json={
        "title": "Forged", "media_id": "00000000-0000-0000-0000-000000000000"}, headers=admin("catalog-forged-0001"))
    assert missing.status_code == 404
    publish = await client.patch(f"/api/admin/v1/partners/catalog/{created.json()['id']}",
        json={"state": "published", "revision": 1, "reason": "Test publish"}, headers=admin("catalog-publish-0001"))
    assert publish.status_code == 200 and publish.json()["revision"] == 2
    conflict = await client.patch(f"/api/admin/v1/partners/catalog/{created.json()['id']}",
        json={"state": "archived", "revision": 1, "reason": "Stale editor"}, headers=admin("catalog-stale-0001"))
    assert conflict.status_code == 409


async def test_chunked_oversized_upload_is_bounded_without_content_length(client, app):
    app.state.settings.media_max_bytes = 1024
    async def chunks():
        yield b'--upload\r\nContent-Disposition: form-data; name="file"; filename="large.mp4"\r\nContent-Type: video/mp4\r\n\r\n'
        for _ in range(100):
            yield b"x" * 1024
            await asyncio.sleep(0)
    response = await client.post("/api/admin/v1/partners/media", content=chunks(), headers={
        **admin(), "Content-Type": "multipart/form-data; boundary=upload"})
    assert response.status_code == 413


async def test_upload_rejects_extra_files_and_invalid_container(client, app):
    response = await client.post("/api/admin/v1/partners/media", files={
        "file": ("fake.mp4", b"\x00\x00\x00\x18ftypmp42" + b"x" * 10, "video/mp4")}, headers=admin())
    assert response.status_code == 422
    response = await client.post("/api/admin/v1/partners/media", files=[
        ("file", ("one.mp4", b"one", "video/mp4")), ("file", ("two.mp4", b"two", "video/mp4"))], headers=admin())
    assert response.status_code == 400


async def test_upload_bulkhead_honors_per_app_concurrency(client, app, clip, monkeypatch):
    app.state.settings.media_upload_concurrency = 1
    validating = 0
    maximum = 0
    async def slow_validation(path):
        nonlocal validating, maximum
        validating += 1
        maximum = max(maximum, validating)
        try:
            await asyncio.sleep(0.05)
        finally:
            validating -= 1

    class Storage:
        uploads = 0
        def upload_fileobj(self, file, bucket, key, ExtraArgs):
            assert file.read()
            self.uploads += 1
        def close(self):
            pass

    store = Storage()
    monkeypatch.setattr(media, "validate_video", slow_validation)
    monkeypatch.setattr(media, "storage", lambda _: store)
    payload = {"file": ("circle.mp4", clip.read_bytes(), "video/mp4")}
    first, second = await asyncio.gather(*[
        client.post("/api/admin/v1/partners/media", files=payload, headers=admin(key))
        for key in ("bulkhead-first-0001", "bulkhead-second-0001")])
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] != second.json()["id"]
    assert maximum == 1 and store.uploads == 2


async def test_upload_timeout_includes_waiting_for_a_slot(client, app, clip, monkeypatch):
    app.state.partners_media_slots = asyncio.Semaphore(0)
    real_timeout = asyncio.timeout
    monkeypatch.setattr(media.asyncio, "timeout", lambda _: real_timeout(0.01))
    response = await asyncio.wait_for(client.post("/api/admin/v1/partners/media", files={
        "file": ("circle.mp4", clip.read_bytes(), "video/mp4")}, headers=admin()), timeout=0.5)
    assert response.status_code == 408
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Media.id))) == 0


async def test_circle_normalizes_landscape_and_trims_to_sixty_seconds(clip, tmp_path):
    source = tmp_path / "wide.mkv"
    output = tmp_path / "normalized.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:r=2:d=62",
                    "-c:v", "mpeg4", str(source)], check=True, capture_output=True)
    converted, duration, trimmed = await media.normalize_circle(
        str(source), str(output), source.stat().st_size, 20 * 1024 * 1024)
    assert converted and trimmed and 59 <= duration <= 60
    assert (await media.video_info(str(output)))[0]["width"] == 64
    assert await media.normalize_circle(
        str(clip), str(output), clip.stat().st_size, 20 * 1024 * 1024) == (False, 1, False)

    quicktime = tmp_path / "square.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-c", "copy", str(quicktime)],
                   check=True, capture_output=True)
    assert await media.normalize_circle(
        str(quicktime), str(output), quicktime.stat().st_size, 20 * 1024 * 1024) == (True, 1, False)
