import json

import pytest
from sqlalchemy import func, select
from test_circles import context, tap

from gramly_partners import circles_bot
from gramly_partners.circles_models import Author, Clip, ClipAccess, Customer
from gramly_partners.models import Media, Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def setup(app, *, direct=False):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = direct
    async with sessions() as session, session.begin():
        authors = [Author(name=name, gender=gender, teaser=name + " preview", profile="Private", published=published)
                   for name, gender, published in [("Old", "female", True), ("New", "female", True),
                                                  ("Other category", "male", True), ("Hidden", "female", False)]]
        session.add_all(authors)
        await session.flush()
        clips = []
        for i, (author, order, state) in enumerate([(0, 0, "live"), (0, 3, "live"), (1, 10, "live"),
                (1, 2, "live"), (1, 2, "live"), (2, 0, "live"), (3, 0, "live"),
                (1, 0, "draft"), (1, 0, "archived")]):
            media = Media(id=f"feed-{i}", storage_key=f"feed-{i}", size_bytes=1,
                          content_type="video/mp4", uploaded_by="test")
            session.add(media)
            await session.flush()
            clip = Clip(author_id=authors[author].id, media_id=media.id, title=f"Clip {i}", sort_order=order,
                        published_at=None if state == "draft" else utcnow(),
                        archived_at=utcnow() if state == "archived" else None)
            session.add(clip)
            await session.flush()
            clips.append(clip.id)
        author_ids = [a.id for a in authors]
    await tap(sessions, settings, keys, 501)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 501))
        user.gender, user.views, user.trial_remaining = "female", 20, 0
    return sessions, settings, keys, author_ids, clips


async def videos(sessions, keys):
    async with sessions() as session:
        return [json.loads(keys.decrypt(row.payload_ciphertext))["circles_clip_id"] for row in
                await session.scalars(select(Outbox).where(Outbox.method == "sendVideoNote").order_by(Outbox.id))]


@pytest.mark.parametrize("direct", [False, True])
async def test_feed_groups_newest_authors_first_and_preserves_clip_order(app, direct):
    sessions, settings, keys, _, clips = await setup(app, direct=direct)
    for _ in range(6):
        await tap(sessions, settings, keys, 501, "next")
    assert await videos(sessions, keys) == [clips[3], clips[4], clips[2], clips[0], clips[1]]
    async with sessions() as session:
        assert (await session.scalar(select(Customer))).views == 15
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 5


async def test_skip_cursor_crosses_author_boundary_and_handles_equal_clip_order(app):
    sessions, settings, keys, _, clips = await setup(app, direct=True)
    for previous in (clips[3], clips[2], clips[0], clips[1]):
        await tap(sessions, settings, keys, 501, f"skip:{previous}")
    assert await videos(sessions, keys) == [clips[4], clips[0], clips[1]]
    async with sessions() as session:
        assert (await session.scalar(select(Customer))).views == 17


async def test_selected_author_keeps_own_order_then_next_returns_to_newest_unseen(app):
    sessions, settings, keys, authors, clips = await setup(app, direct=True)
    await tap(sessions, settings, keys, 501, f"more:{authors[0]}")
    await tap(sessions, settings, keys, 501, "next")
    await tap(sessions, settings, keys, 501, f"clip:{clips[0]}")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": True}
        await circles_bot.view(session, keys, user, author_id=authors[1], after_id=clips[3], direct=True)
    assert await videos(sessions, keys) == [clips[0], clips[3], clips[0], clips[4]]
    async with sessions() as session:
        assert (await session.scalar(select(Customer))).views == 17


@pytest.mark.parametrize("direct", [False, True])
async def test_author_cards_newest_first_and_cursor_does_not_loop(app, direct):
    sessions, settings, keys, authors, _ = await setup(app, direct=direct)
    for cursor in ([0, authors[2], authors[1], authors[0]] if direct else [0, 1, 2]):
        await tap(sessions, settings, keys, 501, f"authors:{cursor}")
    async with sessions() as session:
        messages = [json.loads(keys.decrypt(row.payload_ciphertext))["text"] for row in
                    await session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))]
    screens = messages[-4:] if direct else messages[-3:]
    assert all(name in screen for name, screen in zip(
        ["Other category preview", "New preview", "Old preview"], screens[:3], strict=True))
    if direct:
        assert "Анкеты закончились" in screens[-1]
