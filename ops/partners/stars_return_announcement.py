"""One-off, resumable Stars announcement; the existing worker owns all delivery limits."""
import asyncio
import json

from gramly_partners.circles_campaign_models import (
    Campaign,
    CampaignPolicy,
    CampaignPublication,
    CampaignRecipient,
    CampaignTemplate,
)
from gramly_partners.circles_campaigns import changed, notice_values
from gramly_partners.circles_models import Customer, CustomerBotState
from gramly_partners.circles_payments import stars_enabled
from gramly_partners.circles_ui import EMOJI, keyboard_button
from gramly_partners.config import get_settings
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import AdminAudit, Outbox, utcnow
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

KEY = 20261205
TARGET = "method:views:stars:0"
MESSAGE = ("⭐️ Оплата Stars снова доступна\n\n"
           "Пупсик, вернули оплату Telegram Stars! Пакеты просмотров и анкеты снова можно оплачивать "
           "прямо в Telegram.\n\nВыбирай, что посмотреть дальше 👀")


def template_values():
    return {"kind": "stars_return", "message": MESSAGE, "enabled": True, "rich_text": {"message": [
        {"type": "bold", "offset": 0, "length": len(MESSAGE.split("\n")[0].encode("utf-16-le")) // 2},
        {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": EMOJI["stars"][0]},
        {"type": "custom_emoji", "offset": len(MESSAGE[:-1].encode("utf-16-le")) // 2,
         "length": 2, "custom_emoji_id": EMOJI["see"][0]},
    ]}}


def audience(settings, at):
    return (Customer.interface_bot_id == settings.interface_bot_id, ~Customer.is_test, ~Customer.delivery_blocked,
            select(CustomerBotState.customer_id).where(CustomerBotState.customer_id == Customer.id,
                CustomerBotState.interface_bot_id == settings.interface_bot_id,
                CustomerBotState.started_at <= at).exists())


async def limits(session):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    await session.execute(text("SET LOCAL lock_timeout='50ms'"))


async def create(session, settings):
    await limits(session)
    assert await session.scalar(text("SELECT pg_try_advisory_xact_lock(8732841,20261205)"))
    prior = await session.scalar(select(CampaignPublication.campaign_id).where(
        CampaignPublication.interface_bot_id == settings.interface_bot_id, ~CampaignPublication.is_test,
        CampaignPublication.kind == "stars_return", CampaignPublication.resource_id == KEY))
    if prior:
        return prior
    assert settings.payment_environment == "live" and not settings.telegram_test_environment
    assert settings.circles_campaigns_enabled and settings.circles_stars_offers_enabled and stars_enabled(settings)
    policy = await session.get(CampaignPolicy, 1)
    assert policy and policy.enabled and policy.recurring
    template = CampaignTemplate(**template_values())
    campaign = Campaign(interface_bot_id=settings.interface_bot_id, is_test=False,
                        kind="recurring", ready_at=utcnow())
    session.add_all([template, campaign])
    await session.flush()
    session.add(CampaignPublication(interface_bot_id=settings.interface_bot_id, is_test=False,
        kind="stars_return", resource_id=KEY, campaign_id=campaign.id))
    session.add(AdminAudit(actor="codex:explicit-owner-request", action="CREATE Stars return announcement",
        resource=f"circles_campaign:{campaign.id}", reason="One-off announcement requested by owner; existing "
        "marketing quotas, technical delivery blocks and shared 1/s rate preserved", result="success"))
    return campaign.id


async def batch(session, settings, keyring, campaign_id):
    await limits(session)
    policy = await session.get(CampaignPolicy, 1, with_for_update=True)
    campaign = await session.get(Campaign, campaign_id, with_for_update=True)
    assert campaign and campaign.interface_bot_id == settings.interface_bot_id and not campaign.is_test
    if campaign.scan_complete:
        return {"complete": True, "queued": 0}
    if not policy or not policy.enabled or not policy.recurring:
        return {"complete": False, "queued": 0, "paused": True}
    waiting = select(CampaignRecipient.id).where(CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.status.in_(("queued", "sending"))).limit(100).subquery()
    slots = max(0, 100 - await session.scalar(select(func.count()).select_from(waiting)))
    if not slots:
        return {"complete": False, "queued": 0}
    template = await session.scalar(select(CampaignTemplate).where(
        CampaignTemplate.kind == "stars_return").order_by(CampaignTemplate.id).limit(1))
    assert template and template.message == MESSAGE
    unseen = ~select(CampaignRecipient.id).where(CampaignRecipient.campaign_id == campaign.id,
        CampaignRecipient.customer_id == Customer.id).exists()
    busy = select(CampaignRecipient.id).where(CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.customer_id == Customer.id, CampaignRecipient.status.in_(("queued", "sending"))).exists()
    query = select(Customer).where(*audience(settings, campaign.created_at), unseen)
    users = list(await session.scalars(query.where(Customer.id > campaign.recipient_cursor, ~busy)
        .order_by(Customer.id).limit(min(5, slots))))
    if not users:
        campaign.recipient_cursor = 0
        campaign.scan_complete = not bool(await session.scalar(query.with_only_columns(Customer.id).limit(1)))
        return {"complete": campaign.scan_complete, "queued": 0}
    campaign.recipient_cursor = users[-1].id
    for user in users:
        recipient = await session.scalar(insert(CampaignRecipient).values(campaign_id=campaign.id,
            customer_id=user.id, interface_bot_id=settings.interface_bot_id, is_test=False,
            template_id=template.id, target=TARGET, status="queued").on_conflict_do_nothing().returning(CampaignRecipient))
        if recipient is None:
            continue
        values = notice_values(settings, keyring, user, recipient, template, campaign.kind)
        payload = json.loads(keyring.decrypt(values["payload_ciphertext"]))
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        button.update(keyboard_button("Оплатить Stars", "stars", "success"))
        values["payload_ciphertext"] = keyring.encrypt(json.dumps(payload))
        row = Outbox(**values)
        session.add(row)
        await session.flush()
        recipient.outbox_id = row.id
        changed(session, recipient, "queued")
    return {"complete": False, "queued": len(users)}


async def main():
    settings = get_settings()
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    engine = create_async_engine(settings.database_url, pool_size=1, max_overflow=0, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False, info={"transport_settings": settings})
    try:
        async with sessions() as session, session.begin():
            campaign_id = await create(session, settings)
        print(json.dumps({"campaign_id": campaign_id, "phase": "started"}), flush=True)
        failures = 0
        for _ in range(17280):  # At most 24h; cursor and deduplication survive a Job retry.
            try:
                async with asyncio.timeout(5), sessions() as session, session.begin():
                    result = await batch(session, settings, keys, campaign_id)
                failures = 0
                if result["complete"]:
                    print(json.dumps({"campaign_id": campaign_id, "phase": "fanout_complete"}), flush=True)
                    return
            except (SQLAlchemyError, TimeoutError) as exc:
                failures += 1
                print(json.dumps({"phase": "paused", "error_class": type(exc).__name__}), flush=True)
                if failures >= 12:
                    raise RuntimeError("AnnouncementProducerRepeatedFailure") from None
            await asyncio.sleep(5)
        raise RuntimeError("AnnouncementFanoutDeadline")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
