import io

import pytest
from test_media import admin

from gramly_partners import media
from gramly_partners.auth import resource_permission
from gramly_partners.models import Media


@pytest.fixture
async def preview_file(app, monkeypatch):
    payload = bytes(range(64))
    async with app.state.sessions() as session, session.begin():
        session.add(Media(id="range-preview", storage_key="private/range.mp4", size_bytes=len(payload),
                          content_type="video/mp4", uploaded_by="operator"))

    class Store:
        def __init__(self):
            self.calls, self.bodies, self.closed = [], [], False

        def get_object(self, **kwargs):
            assert app.state.sessions.kw["bind"].sync_engine.pool.checkedout() == 0
            self.calls.append(kwargs)
            body = payload
            result = {}
            if selected := kwargs.get("Range"):
                first, last = map(int, selected.removeprefix("bytes=").split("-"))
                body = payload[first:last + 1]
                result["ContentRange"] = f"bytes {first}-{last}/{len(payload)}"
            result["Body"] = io.BytesIO(body)
            result["ContentLength"] = len(body)
            self.bodies.append(result["Body"])
            return result

        def close(self):
            self.closed = True

    store = Store()
    monkeypatch.setattr(media, "storage", lambda _: store)
    return payload, store


@pytest.mark.parametrize("value,first,last", [
    ("bytes=0-1", 0, 1), ("bytes=12-24", 12, 24), ("bytes=60-", 60, 63),
    ("bytes=-8", 56, 63), ("bytes=-128", 0, 63), ("bytes=60-999", 60, 63),
    ("bytes=0-0", 0, 0), (" Bytes=1-2 ", 1, 2),
])
async def test_preview_serves_exact_safari_ranges(client, preview_file, value, first, last):
    payload, store = preview_file
    response = await client.get("/api/admin/v1/partners/media/range-preview", headers={**admin(), "Range": value})
    assert response.status_code == 206
    assert response.content == payload[first:last + 1]
    assert response.headers["content-range"] == f"bytes {first}-{last}/64"
    assert response.headers["content-length"] == str(last - first + 1)
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["cache-control"] == "no-store"
    assert store.calls[0]["Range"] == f"bytes={first}-{last}"
    assert store.closed and store.bodies[0].closed


@pytest.mark.parametrize("value", ["bytes=64-", "bytes=8-2", "bytes=-0", "bytes=-", "bytes=bad", "bytes=" + "9" * 130 + "-"])
async def test_unsatisfiable_range_returns_416_without_s3(client, preview_file, value):
    _, store = preview_file
    response = await client.get("/api/admin/v1/partners/media/range-preview", headers={**admin(), "Range": value})
    assert response.status_code == 416 and response.content == b""
    assert response.headers["content-range"] == "bytes */64"
    assert response.headers["content-length"] == "0"
    assert not store.calls


async def test_full_and_head_preserve_private_delivery(client, preview_file):
    payload, store = preview_file
    response = await client.head("/api/admin/v1/partners/media/range-preview", headers={**admin(), "Range": "bytes=0-1"})
    assert response.status_code == 200 and not response.content
    assert response.headers["content-length"] == "64" and response.headers["accept-ranges"] == "bytes"
    assert not store.calls
    response = await client.get("/api/admin/v1/partners/media/range-preview", headers=admin())
    assert response.status_code == 200 and response.content == payload
    assert response.headers["content-length"] == "64" and "content-range" not in response.headers
    assert "Range" not in store.calls[0]


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_preview_range_requires_real_admin_access(client, preview_file, method):
    _, store = preview_file
    response = await client.request(method, "/api/admin/v1/partners/media/range-preview", headers={"Range": "bytes=0-1"})
    assert response.status_code == 403 and not store.calls
    assert resource_permission("media/range-preview", method) == "content.view"


@pytest.mark.parametrize("headers", [{"Range": "bytes=0-1,4-5"}, {"Range": "other=1-2"},
                                     {"Range": "bytes=0-1", "If-Range": '"unverified-etag"'}])
async def test_unhandled_ranges_fall_back_to_full_response(client, preview_file, headers):
    payload, store = preview_file
    response = await client.get("/api/admin/v1/partners/media/range-preview", headers={**admin(), **headers})
    assert response.status_code == 200 and response.content == payload
    assert "Range" not in store.calls[0]


async def test_storage_ignoring_range_fails_closed_and_closes(client, preview_file):
    _, store = preview_file
    original = store.get_object
    store.get_object = lambda **kwargs: original(**{k: v for k, v in kwargs.items() if k != "Range"})
    response = await client.get("/api/admin/v1/partners/media/range-preview", headers={**admin(), "Range": "bytes=0-1"})
    assert response.status_code == 503
    assert store.closed and store.bodies[0].closed
