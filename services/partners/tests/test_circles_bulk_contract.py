"""Bulk rows use the existing atomic clip-save API, with durable client keys."""
import asyncio

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from gramly_partners import auth
from gramly_partners.circles_admin import router
from gramly_partners.circles_models import Author, Clip
from gramly_partners.circles_ui import EMOJI
from gramly_partners.models import IdempotencyRecord, Media

pytestmark = pytest.mark.asyncio
CLIPS = "/api/admin/v1/partners/circles/clips"


@pytest_asyncio.fixture
async def bulk_api(app):
    settings = app.state.settings
    settings.circles_enabled = True
    app.include_router(router)
    async with app.state.sessions() as session, session.begin():
        author = Author(name="Author", gender="female", teaser="Public", profile="Private", published=True)
        media = Media(id="bulk-contract-media", storage_key="bulk-contract-media", size_bytes=12,
                      content_type="video/mp4", uploaded_by="operator")
        session.add_all([author, media])
        await session.flush()
        author_id = author.id
    headers = {
        "X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret,
        "X-Authentik-Username": "operator", "X-Authentik-Groups": "gramly-owners",
        "X-Gramly-Admin-Request": "1", "Origin": settings.admin_origin,
        "Idempotency-Key": "bulk-save-contract-0001",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8090)),
                                base_url=settings.admin_origin, headers=headers) as client:
        yield client, {"author_id": author_id, "media_id": media.id, "title": "Clip"}


def priced_row(base):
    emoji_id, fallback = EMOJI["like"]
    return {
        **base, "title": f"Кружок {fallback} тест", "price_cents": 735, "stars_price": 57,
        "rub_price_cents": 14900, "sort_order": 143,
        "rich_text": {"title": [
            {"type": "bold", "offset": 0, "length": 6},
            {"type": "custom_emoji", "offset": 7, "length": 2, "custom_emoji_id": emoji_id},
            {"type": "italic", "offset": 10, "length": 4},
        ]},
    }


@pytest.mark.parametrize("status", ["draft", "published", "archived"])
async def test_bulk_row_saves_exact_fields_once_with_concurrent_replay(app, bulk_api, status):
    client, base = bulk_api
    body = {**priced_row(base), "status": status}
    first, replay = await asyncio.gather(client.post(CLIPS, json=body), client.post(CLIPS, json=body))
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    assert first.json() == replay.json()
    result = first.json()
    for field, value in body.items():
        assert result[field] == value, field
    assert bool(result["published_at"]) == (status == "published")
    assert bool(result["archived_at"]) == (status == "archived")

    # A resumed save must retain its original key and frozen body even after an ambiguous response.
    resumed = await client.post(CLIPS, json=body)
    assert resumed.status_code == 200 and resumed.json() == result
    changed = await client.post(CLIPS, json={**body, "title": "Changed after sending", "rich_text": {}})
    assert changed.status_code == 409
    async with app.state.sessions() as session:
        rows = list(await session.scalars(select(Clip)))
        assert len(rows) == 1
        for field in ("title", "author_id", "media_id", "price_cents", "stars_price", "rub_price_cents",
                      "sort_order", "rich_text"):
            assert getattr(rows[0], field) == body[field], field
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 1


@pytest.mark.parametrize("invalid", [
    {"title": " "},
    {"author_id": 999999},
    {"media_id": "missing-media"},
    {"price_cents": 100_000_001},
    {"stars_price": 1.5},
    {"stars_price": 0},
    {"rub_price_cents": 0},
    {"sort_order": 1_000_001},
    {"status": "invalid"},
    {"rich_text": {"profile": [{"type": "bold", "offset": 0, "length": 1}]}},
    {"rich_text": {"title": [{"type": "bold", "offset": 0, "length": 999}]}},
    {"rich_text": {"title": [{"type": "bold", "offset": 8, "length": 1}]}},
    {"rich_text": {"title": [{"type": "custom_emoji", "offset": 0, "length": 1,
                              "custom_emoji_id": EMOJI["like"][0]}]}},
])
async def test_invalid_bulk_row_never_creates_partial_clip_and_can_retry(app, bulk_api, invalid):
    client, base = bulk_api
    body = priced_row(base)
    rejected = await client.post(CLIPS, json={**body, **invalid})
    assert rejected.status_code == 422, rejected.text
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Clip)) == 0
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0
    corrected = await client.post(CLIPS, json=body)
    assert corrected.status_code == 200, corrected.text


@pytest.mark.parametrize("price_field", ["price_cents", "stars_price", "rub_price_cents"])
async def test_each_bulk_price_requires_pricing_manage_without_bypassing_route_auth(
    app, bulk_api, monkeypatch, price_field,
):
    client, base = bulk_api

    async def content_editor(*_args):
        return auth.AdminIdentity("editor", permissions=frozenset({"content.edit"}))

    # Keep actual route permission and mutation-origin checks; limit only the admitted identity's capabilities.
    monkeypatch.setattr(auth, "sso_identity", content_editor)
    rejected = await client.post(CLIPS, json={**base, price_field: 100})
    assert rejected.status_code == 403, rejected.text
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Clip)) == 0
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0


async def test_unpublished_author_blocks_publication_before_creating_clip(app, bulk_api):
    client, base = bulk_api
    async with app.state.sessions() as session, session.begin():
        author = await session.get(Author, base["author_id"])
        author.published = False
    body = {**priced_row(base), "status": "published"}
    rejected = await client.post(CLIPS, json=body)
    assert rejected.status_code == 422, rejected.text
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Clip)) == 0
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0
    draft = await client.post(CLIPS, json={**body, "status": "draft"})
    assert draft.status_code == 200, draft.text


async def test_existing_single_upload_contract_still_allows_omitted_prices(app, bulk_api):
    client, base = bulk_api
    created = await client.post(CLIPS, json=base)
    assert created.status_code == 200, created.text
    result = created.json()
    assert result["status"] == "draft"
    assert all(result[field] is None for field in ("price_cents", "stars_price", "rub_price_cents"))
