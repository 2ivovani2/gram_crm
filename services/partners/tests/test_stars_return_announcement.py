import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from test_circles_campaigns import reserve, setup

from gramly_partners import circles_campaigns
from gramly_partners.circles_campaign_models import Campaign, CampaignRecipient, CampaignTemplate
from gramly_partners.circles_models import Customer, CustomerBotState
from gramly_partners.models import Outbox

spec = importlib.util.spec_from_file_location("stars_announcement",
    Path(__file__).resolve().parents[3] / "ops/partners/stars_return_announcement.py")
announcement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(announcement)
pytestmark = pytest.mark.asyncio


async def prepare(app, monkeypatch, actors):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch, actors=actors)
    settings.payment_environment = "live"
    settings.telegram_test_environment = False
    monkeypatch.setattr(announcement, "stars_enabled", lambda settings: True)
    async with sessions() as session, session.begin():
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        for user in users:
            user.is_test, user.interface_bot_id = False, settings.interface_bot_id
            state = await session.get(CustomerBotState, (user.id, settings.interface_bot_id))
            if state:
                state.started_at = now-timedelta(hours=1)
            else:
                session.add(CustomerBotState(customer_id=user.id, interface_bot_id=settings.interface_bot_id,
                    started_at=now-timedelta(hours=1), snapshot={}))
    return sessions, settings, keys, now


async def test_single_campaign_and_template_not_added_to_recurring_rotation(app, monkeypatch):
    sessions, settings, keys, now = await prepare(app, monkeypatch, (301, 302, 303, 304))
    async with sessions() as session, session.begin():
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        users[1].delivery_blocked, users[2].is_test, users[3].interface_bot_id = True, True, 999
        campaign_id = await announcement.create(session, settings)
        assert await announcement.create(session, settings) == campaign_id
        assert await session.scalar(select(func.count()).select_from(Campaign)) == 1
        assert await session.scalar(select(func.count()).select_from(CampaignTemplate).where(
            CampaignTemplate.kind == "stars_return")) == 1
        result = await announcement.batch(session, settings, keys, campaign_id)
        assert result["queued"] == 1
        assert (await announcement.batch(session, settings, keys, campaign_id))["complete"]
        recipient = await session.scalar(select(CampaignRecipient))
        assert recipient.customer_id == users[0].id and recipient.target == announcement.TARGET
        outbox = await session.get(Outbox, recipient.outbox_id)
        payload = json.loads(keys.decrypt(outbox.payload_ciphertext))
        assert "<tg-emoji" in payload["text"] and "<b>" in payload["text"]
        assert "Оплата Stars снова доступна" in payload["text"]
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        assert button["text"] == "Оплатить Stars" and button["icon_custom_emoji_id"]
        assert payload["_circles_notice"]["policy"] == 3 and outbox.circles_notice
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 1
        recipient.status, recipient.message_id = "sent", 123
        assert await circles_campaigns.handle_click(session, settings, users[0],
            {"message": {"message_id": 123, "chat": {"id": users[0].telegram_id}}},
            f"campaign:{recipient.id}:open") == "method:views:stars:0"


async def test_shared_rate_and_activity_guard_apply_to_announcement(app, monkeypatch):
    sessions, settings, keys, now = await prepare(app, monkeypatch, (301, 302, 303))
    async with sessions() as session, session.begin():
        campaign_id = await announcement.create(session, settings)
        await announcement.batch(session, settings, keys, campaign_id)
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        users[2].last_activity_at = now
        recipients = list(await session.scalars(select(CampaignRecipient).order_by(CampaignRecipient.id)))
        rows = [await session.get(Outbox, r.outbox_id) for r in recipients]
        payloads = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows]
    assert await reserve(sessions, settings, rows[0], payloads[0]) == "send"
    assert await reserve(sessions, settings, rows[1], payloads[1]) == "defer"
    assert await reserve(sessions, settings, rows[2], payloads[2]) == "defer"
    async with sessions() as session:
        assert (await session.get(Outbox, rows[2].id)).due_at >= now+timedelta(minutes=30)


async def test_busy_user_is_revisited_without_duplicate_and_late_starts_excluded(app, monkeypatch):
    sessions, settings, keys, now = await prepare(app, monkeypatch, (301, 302))
    async with sessions() as session, session.begin():
        campaign_id = await announcement.create(session, settings)
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        state = await session.get(CustomerBotState, (users[1].id, settings.interface_bot_id))
        state.started_at = now+timedelta(hours=1)
        other = Campaign(interface_bot_id=settings.interface_bot_id, is_test=False,
                         kind="recurring", ready_at=now)
        session.add(other)
        await session.flush()
        busy = CampaignRecipient(campaign_id=other.id, customer_id=users[0].id,
            interface_bot_id=settings.interface_bot_id, is_test=False, template_id=9,
            target="shop:views:0", status="queued")
        session.add(busy)
        await session.flush()
        result = await announcement.batch(session, settings, keys, campaign_id)
        assert not result["complete"] and result["queued"] == 0
        busy.status = "sent"
        await session.flush()
        assert (await announcement.batch(session, settings, keys, campaign_id))["queued"] == 1
        assert (await announcement.batch(session, settings, keys, campaign_id))["complete"]
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient).where(
            CampaignRecipient.campaign_id == campaign_id)) == 1
