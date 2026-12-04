"""Bounded promotion fanout, sharing the existing global marketing rate lock."""
from datetime import timedelta

from sqlalchemy import func, select

from .circles_campaign_models import Campaign, CampaignRecipient, CampaignTemplate
from .circles_models import Customer
from .circles_promotion_models import Promotion, PromotionGift
from .circles_promotions import active, candidates, enabled

INTERVAL = timedelta(hours=12)


def paid(promotion_id, customer_id):
    return select(PromotionGift.order_id).where(PromotionGift.promotion_id == promotion_id,
        PromotionGift.customer_id == customer_id).exists()


async def available(session, settings, user, campaign):
    if not enabled(settings):
        return False
    promo = await session.get(Promotion, campaign.promotion_id)
    if (not promo or not promo.enabled or not promo.notices_enabled or promo.interface_bot_id != settings.interface_bot_id
            or promo.is_test != user.is_test or await session.scalar(select(paid(promo.id,user.id)))):
        return False
    ids = list(await session.scalars(candidates(user).limit(2)))
    return len(ids) == 2


async def latest_attempt(session, campaign, user):
    return await session.scalar(select(CampaignRecipient.attempted_at).join(Campaign)
        .where(Campaign.promotion_id == campaign.promotion_id, CampaignRecipient.customer_id == user.id,
            CampaignRecipient.attempted_at.is_not(None))
        .order_by(CampaignRecipient.attempted_at.desc()).limit(1))


async def tick(session, settings, keyring, waiting_count, now):
    promo = await active(session,settings)
    if not promo or not promo.notices_enabled or waiting_count >= 200:
        return False
    campaign = await session.scalar(select(Campaign).where(Campaign.promotion_id == promo.id)
        .order_by(Campaign.id.desc()).limit(1))
    if campaign is None or campaign.created_at <= now-INTERVAL:
        campaign = Campaign(interface_bot_id=settings.interface_bot_id,is_test=promo.is_test,
            kind="promotion",promotion_id=promo.id,created_at=now,ready_at=now)
        session.add(campaign)
        await session.flush()
    if campaign.ready_at > now:
        return False
    templates=list(await session.scalars(select(CampaignTemplate).where(
        CampaignTemplate.id.in_(promo.template_ids),CampaignTemplate.enabled).order_by(CampaignTemplate.id)))
    if not templates:
        return False
    existing=select(CampaignRecipient.id).where(CampaignRecipient.campaign_id == campaign.id,
        CampaignRecipient.customer_id == Customer.id).exists()
    busy=select(CampaignRecipient.id).where(CampaignRecipient.customer_id == Customer.id,
        CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.status.in_(("queued","sending"))).exists()
    from .circles_campaigns import IDLE, RECIPIENT_BATCH, enqueue_notices
    last = select(CampaignRecipient.attempted_at).join(Campaign).where(
        Campaign.promotion_id == promo.id, CampaignRecipient.customer_id == Customer.id,
        CampaignRecipient.attempted_at.is_not(None)).order_by(CampaignRecipient.attempted_at.desc()).limit(1).correlate(Customer)
    previous = select(CampaignRecipient.template_id).where(CampaignRecipient.customer_id == Customer.id,
        CampaignRecipient.attempted_at.is_not(None)).order_by(CampaignRecipient.attempted_at.desc()).limit(1).correlate(Customer)
    users=list((await session.execute(select(Customer,
        func.array(candidates(Customer).correlate(Customer).limit(2).scalar_subquery()),
        last.scalar_subquery(), previous.scalar_subquery()).where(Customer.id > campaign.recipient_cursor,
        Customer.interface_bot_id == settings.interface_bot_id,Customer.is_test == promo.is_test,
        ~Customer.delivery_blocked,Customer.last_activity_at <= now-IDLE,~existing,~busy,
        ~paid(promo.id,Customer.id)).order_by(Customer.id).limit(min(RECIPIENT_BATCH,200-waiting_count))
        .with_for_update(of=Customer, skip_locked=True))).all())
    if not users:
        campaign.recipient_cursor=0
        campaign.scan_complete=True
        campaign.ready_at=now+timedelta(seconds=60)
        return False
    notices = []
    for user, eligible, last, previous in users:
        campaign.recipient_cursor=user.id
        if len(eligible) != 2:
            continue
        if last and last > now-INTERVAL:
            continue
        template=next((t for t in templates if t.id > (previous or 0)),templates[0])
        recipient=CampaignRecipient(campaign_id=campaign.id,customer_id=user.id,
            interface_bot_id=settings.interface_bot_id,is_test=promo.is_test,template_id=template.id,
            target="promotion",created_at=now,status="queued")
        session.add(recipient)
        notices.append((user, recipient, template, "promotion"))
    if notices:
        await session.flush()
        await enqueue_notices(session,settings,keyring,notices)
    return True
