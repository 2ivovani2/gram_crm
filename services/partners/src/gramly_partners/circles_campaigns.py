"""Bounded optional campaigns; business replies and payments always win."""
import json
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import case, func, literal, or_, select, text, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from .circles_campaign_models import (
    Campaign,
    CampaignAttempt,
    CampaignAttribution,
    CampaignChange,
    CampaignPolicy,
    CampaignPublication,
    CampaignRecipient,
    CampaignTemplate,
)
from .circles_models import Author, Clip, ClipAccess, Customer, Task, TaskChannelClaim
from .circles_text import render_text
from .circles_ui import EMOJI, markup
from .interface_transport import activated, origin
from .models import Outbox, utcnow

PLANNING_INTERVAL_SECONDS = 5
RECIPIENT_BATCH = 5  # Match the shared 1/s send rate over one planner interval.
MAX_PER_DAY = 4
INTERVAL = timedelta(hours=4)
IDLE = timedelta(minutes=30)
DEFAULTS = (
    ('task', 'Хочешь просмотры бесплатно? Забирай за подписку ✨'),
    ('task', 'Пупсик, для тебя новое задание 👀 Подпишись на канал и получи просмотры.'),
    ('task', 'Пополнить просмотры можно бесплатно ✨ Открой новое задание.'),
    ('task', 'Есть новое задание с наградой 🎁 Заглянешь за просмотрами?'),
    ('clips', 'Пупсик, появились новые кружки 👀 Заходи знакомиться с авторами.'),
    ('clips', 'В каталоге новые кружки ✨ Выбирай, что посмотреть дальше.'),
    ('clips', 'Лови свежую подборку 👀 Новые кружки уже в каталоге.'),
    ('clips', 'Есть кое-что новенькое ✨ Загляни в каталог кружков.'),
    ('repeat', 'Пупсик, заглянешь? 👀 Выбирай кружки, которые тебе нравятся.'),
    ('repeat', 'Продолжим знакомство? ✨ Твоя следующая подборка ждёт.'),
    ('repeat', 'Хочется ещё? 👀 Открой каталог, магазин или задания с наградой.'),
    ('repeat', 'Загляни на минутку ✨ Выбирай, чем продолжить просмотр.'),
)


def enabled(settings):
    return bool(settings.circles_enabled and getattr(settings, 'circles_campaigns_enabled', False))


def seed_templates():
    rows = []
    for ident, (kind, message) in enumerate(DEFAULTS, 1):
        fallback = EMOJI['see'][1]
        text = fallback + ' ' + message
        rows.append(dict(id=ident, kind=kind, message=text, enabled=True,
                         rich_text={'message': [{'type': 'custom_emoji', 'offset': 0,
                            'length': len(fallback.encode('utf-16-le')) // 2, 'custom_emoji_id': EMOJI['see'][0]}]}))
    return rows


def changed(session, recipient, event):
    session.add(CampaignChange(interface_bot_id=recipient.interface_bot_id, is_test=recipient.is_test,
        campaign_id=recipient.campaign_id, recipient_id=recipient.id, event=event,
        data={'customer_id': recipient.customer_id, 'status': recipient.status, 'template_id': recipient.template_id,
              'target': recipient.target, 'created_at': recipient.created_at.isoformat(), 'attempted_at': recipient.attempted_at.isoformat() if recipient.attempted_at else None,
              'sent_at': recipient.sent_at.isoformat() if recipient.sent_at else None,
              'clicked_at': recipient.clicked_at.isoformat() if recipient.clicked_at else None,
              'last_clicked_at': recipient.last_clicked_at.isoformat() if recipient.last_clicked_at else None,
              'error_code': recipient.error_code}))


async def record_publication(session, settings, kind, resource_id):
    if not enabled(settings) or kind not in {'task', 'clip'}:
        return
    policy = await session.get(CampaignPolicy, 1, with_for_update=True)
    if not policy or not policy.enabled or not getattr(policy, 'new_tasks' if kind == 'task' else 'new_clips'):
        return
    realm = settings.payment_environment == 'test'
    scope = (CampaignPublication.interface_bot_id == settings.interface_bot_id,
             CampaignPublication.is_test == realm, CampaignPublication.kind == kind,
             CampaignPublication.resource_id == resource_id)
    if await session.scalar(select(CampaignPublication.id).where(*scope)):
        return
    now = utcnow()
    policy.scan_due_at = now
    campaign = await session.scalar(select(Campaign).where(Campaign.interface_bot_id == settings.interface_bot_id,
        Campaign.is_test == realm, Campaign.kind == kind, Campaign.created_at >= now-timedelta(minutes=10)).order_by(Campaign.id).limit(1))
    if campaign is None:
        campaign = Campaign(interface_bot_id=settings.interface_bot_id, is_test=realm, kind=kind,
                            ready_at=now, created_at=now)
        session.add(campaign)
        await session.flush()
    if campaign.ready_at > now:
        campaign.ready_at = now
    if campaign.scan_complete:
        campaign.scan_complete, campaign.recipient_cursor, campaign.ready_at = False, 0, now
    session.add(CampaignPublication(interface_bot_id=settings.interface_bot_id, is_test=realm,
                                   kind=kind, resource_id=resource_id, campaign_id=campaign.id))


def task_query(session, user, resource_ids=None):
    transport = session.info.get('transport_settings')
    if not hasattr(Task, 'channel_id') or not transport or not transport.circles_tasks_enabled:
        return None
    query = select(Task.id).where(Task.kind == 'channel', Task.published,
        Task.is_test == user.is_test, Task.channel_check_status == 'ready',
        Task.channel_bot_id == user.interface_bot_id,
        ~select(TaskChannelClaim.task_id).where(TaskChannelClaim.customer_id == user.id,
            TaskChannelClaim.channel_id == Task.channel_id).correlate_except(TaskChannelClaim).exists())
    if resource_ids is not None:
        query = query.where(Task.id.in_(resource_ids))
    return query.order_by(Task.id.desc()).limit(1)


async def task_target(session, user, resource_ids=None):
    query = task_query(session, user, resource_ids)
    ident = await session.scalar(query) if query is not None else None
    return f'task:{ident}' if ident else None


def clip_query(user, resource_ids=None):
    query = select(Clip.author_id).join(Author).where(Author.published,
        Clip.published_at.is_not(None), Clip.archived_at.is_(None),
        ~select(ClipAccess.clip_id).where(ClipAccess.customer_id == user.id,
            ClipAccess.clip_id == Clip.id, ClipAccess.access_kind == 'permanent').correlate_except(ClipAccess).exists())
    if resource_ids is not None:
        query = query.where(Clip.id.in_(resource_ids))
    return query.order_by(Clip.id.desc()).limit(1)


async def clip_target(session, user, resource_ids=None):
    ident = await session.scalar(clip_query(user, resource_ids))
    return f'author:{ident}' if ident else None


async def target_for(session, user, campaign, previous=None):
    if campaign.kind in {'task', 'clip'}:
        ids = list(await session.scalars(select(CampaignPublication.resource_id).where(
            CampaignPublication.campaign_id == campaign.id).order_by(CampaignPublication.id).limit(1000)))
        return await (task_target(session, user, ids) if campaign.kind == 'task' else clip_target(session, user, ids))
    task = task_query(session, user)
    task_id, author_id = (await session.execute(select(
        task.scalar_subquery() if task is not None else literal(None),
        clip_query(user).scalar_subquery()))).one()
    options = [f'task:{task_id}' if task_id else None, f'author:{author_id}' if author_id else None]
    if options[1] and user.views <= 0 and user.trial_remaining <= 0:
        options.append('shop:views:0')
    options = [x for x in options if x]
    if not options:
        return None
    previous_kind = (previous or '').split(':')[0]
    for index, option in enumerate(options):
        if option.split(':')[0] == previous_kind:
            return options[(index + 1) % len(options)]
    return options[0]


async def available(session, settings, user, recipient=None):
    if not user or user.delivery_blocked or not activated(settings, user):
        return False
    if user.is_test != (settings.payment_environment == 'test'):
        return False
    if recipient:
        campaign = await session.get(Campaign, recipient.campaign_id)
        if (campaign is None or campaign.interface_bot_id != settings.interface_bot_id or campaign.is_test != user.is_test
                or campaign.kind in {'task', 'clip'} and campaign.created_at < utcnow()-timedelta(hours=24)):
            return False
        if campaign.kind == 'promotion':
            from .circles_promotion_campaign import available as promotion_available
            return await promotion_available(session, settings, user, campaign)
        if recipient.target.startswith('task:'):
            return await task_target(session, user, [int(recipient.target.split(':')[1])]) == recipient.target
        if recipient.target.startswith('author:'):
            return bool(await session.scalar(select(Clip.id).join(Author).where(
                Author.id == int(recipient.target.split(':')[1]), Author.published,
                Clip.published_at.is_not(None), Clip.archived_at.is_(None),
                ~select(ClipAccess.clip_id).where(ClipAccess.customer_id == user.id,
                    ClipAccess.clip_id == Clip.id, ClipAccess.access_kind == 'permanent').exists()).limit(1)))
        if recipient.target.startswith('shop:'):
            return bool(await clip_target(session, user))
    return True


async def reconcile(session, settings, policy):
    """Sweep a durable, bounded window; probe each outbox only by primary key.

    A plain outer join can choose a merge scan through the entire interactive
    outbox prefix even when no stale recipient is returned. LATERAL LIMIT 1
    keeps that work bounded by the recipient window, independently of history.
    """
    realm = settings.payment_environment == 'test'
    identifiers = list(await session.scalars(select(CampaignRecipient.id).where(
        CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.is_test == realm,
        CampaignRecipient.status.in_(('queued', 'sending')),
        CampaignRecipient.id > policy.reconcile_cursor).order_by(CampaignRecipient.id).limit(200)))
    policy.reconcile_cursor = identifiers[-1] if identifiers else 0
    if not identifiers:
        return
    probe = select(Outbox.id, Outbox.status).where(Outbox.id == CampaignRecipient.outbox_id).limit(1).lateral()
    stale = list((await session.execute(select(CampaignRecipient, probe.c.status).outerjoin(probe, true()).where(
        CampaignRecipient.id.in_(identifiers), CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.is_test == realm, CampaignRecipient.status.in_(('queued', 'sending')),
        or_(probe.c.id.is_(None), probe.c.status.in_(('unknown', 'dead', 'cancelled')))).limit(20)
        .with_for_update(of=CampaignRecipient, skip_locked=True))).all())
    for recipient, state in stale:
        recipient.status = ({'dead': 'error'}.get(state, state) if state is not None
                            else 'unknown' if recipient.attempted_at else 'cancelled')
        changed(session, recipient, recipient.status)
    if stale:
        await session.flush()

def recurring_attempts(customer_id, now):
    # The kind join also protects mixed rollout: old workers use the legacy
    # true default even for news until the bounded post-rollout classification.
    return select(CampaignAttempt.at).join(CampaignRecipient,
        CampaignRecipient.id == CampaignAttempt.recipient_id).join(Campaign,
        Campaign.id == CampaignRecipient.campaign_id).where(
        CampaignAttempt.customer_id == customer_id, CampaignAttempt.is_recurring,
        Campaign.kind.in_(('recurring', 'promotion')), CampaignAttempt.at > now-timedelta(hours=24)
    ).order_by(CampaignAttempt.at.desc()).limit(4)


def notice_values(settings, keyring, user, recipient, template, kind):
    button = 'Выбрать анкету + подарок' if kind == 'promotion' else 'Получить просмотры' if recipient.target.startswith('task:') else 'Выбрать просмотры' if recipient.target.startswith('shop:') else 'Смотреть кружки'
    return dict(chat_id=user.telegram_id, interface_bot_id=settings.interface_bot_id,
        method='sendMessage', circles_notice=True, payload_ciphertext=keyring.encrypt(json.dumps({
            'chat_id': user.telegram_id, 'text': render_text(template, 'message'), 'parse_mode': 'HTML',
            'reply_markup': markup([[(button, f'campaign:{recipient.id}:open',
                'tasks' if recipient.target.startswith('task:') else 'watch', 'success')]]),
            '_circles_notice': {'policy': 3, 'recipient_id': recipient.id, 'customer_id': user.id,
                                'revision': user.notice_revision, 'kind': kind}})))


async def enqueue_notices(session, settings, keyring, notices):
    if not notices:
        return
    # RETURNING preserves the association without flushing the whole session per recipient.
    ids = list(await session.scalars(insert(Outbox).returning(Outbox.id, sort_by_parameter_order=True),
        [notice_values(settings, keyring, *notice) for notice in notices]))
    for ident, (_, recipient, template, _) in zip(ids, notices, strict=True):
        recipient.status, recipient.template_id, recipient.outbox_id = 'queued', template.id, ident
        changed(session, recipient, 'queued')


async def preempt_recurring(session, settings, keyring, customer_ids=None):
    realm = settings.payment_environment == 'test'
    query = select(CampaignRecipient).join(Campaign).where(
        CampaignRecipient.interface_bot_id == settings.interface_bot_id, CampaignRecipient.is_test == realm,
        CampaignRecipient.status == 'queued', Campaign.kind.in_(('recurring', 'promotion')))
    if customer_ids is not None:
        query = query.where(CampaignRecipient.customer_id.in_(customer_ids))
    candidates = list(await session.scalars(query.order_by(CampaignRecipient.id).limit(20)
        .with_for_update(of=CampaignRecipient, skip_locked=True)))
    if not candidates:
        return
    # A worker can already hold Outbox while waiting for our Policy lock.
    # Never wait in the opposite order, and never supersede an in-flight send.
    rows = {row.id: row for row in await session.scalars(select(Outbox).where(
        Outbox.id.in_([r.outbox_id for r in candidates if r.outbox_id is not None]),
        Outbox.status == 'pending', Outbox.lease_token.is_(None), Outbox.lease_until.is_(None))
        .with_for_update(skip_locked=True))}
    for recipient in candidates:
        row = rows.get(recipient.outbox_id)
        if row is None or recipient.attempted_at is not None and row.last_error_code is None:
            continue
        # pending+error is a definite, nonambiguous retry. Attempts remain in
        # the quota/audit; processing/unknown/dead rows never reach this branch.
        row.status, row.payload_ciphertext = 'cancelled', keyring.encrypt('{}')
        recipient.status, recipient.error_code = 'cancelled', 'superseded_by_news'
        changed(session, recipient, 'cancelled')
    await session.flush()


async def news_tick(session, settings, keyring, policy, now):
    realm = settings.payment_environment == 'test'
    kinds = [kind for kind, allowed in [('task', policy.new_tasks), ('clip', policy.new_clips)] if allowed]
    active = select(Campaign.id).where(Campaign.interface_bot_id == settings.interface_bot_id,
        Campaign.is_test == realm, Campaign.kind.in_(kinds), ~Campaign.scan_complete,
        Campaign.created_at >= now-timedelta(hours=24), Campaign.ready_at <= now).order_by(
            case((Campaign.kind == 'task', 0), else_=1), Campaign.created_at, Campaign.id).limit(1)
    pending = select(CampaignRecipient.id).where(CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.is_test == realm, CampaignRecipient.status == 'scheduled').limit(1)
    old = select(Campaign.id).where(Campaign.interface_bot_id == settings.interface_bot_id,
        Campaign.is_test == realm, Campaign.kind.in_(('task', 'clip')), ~Campaign.scan_complete,
        Campaign.created_at < now-timedelta(hours=24)).order_by(Campaign.id).limit(1)
    campaign_id, scheduled_id, old_id = (await session.execute(select(
        active.scalar_subquery(), pending.scalar_subquery(), old.scalar_subquery()))).one()
    if campaign_id is None and scheduled_id is None and old_id is None:
        return False
    if old_id is not None:
        old_campaigns = list(await session.scalars(select(Campaign).where(
            Campaign.interface_bot_id == settings.interface_bot_id, Campaign.is_test == realm,
            Campaign.kind.in_(('task', 'clip')), ~Campaign.scan_complete,
            Campaign.created_at < now-timedelta(hours=24)).order_by(Campaign.id).limit(10)))
        for expired_campaign in old_campaigns:
            expired_campaign.scan_complete = True
    templates = list(await session.scalars(select(CampaignTemplate).where(CampaignTemplate.enabled).order_by(CampaignTemplate.id)))
    by_kind = {kind: [row for row in templates if row.kind == kind] for kind in ('task', 'clips', 'repeat')}
    kinds = [kind for kind in kinds if by_kind['task' if kind == 'task' else 'clips']]
    if scheduled_id is not None:
        expired = list((await session.execute(select(CampaignRecipient, Campaign.created_at).join(Campaign).where(
            CampaignRecipient.interface_bot_id == settings.interface_bot_id, CampaignRecipient.is_test == realm,
            CampaignRecipient.status == 'scheduled', or_(Campaign.created_at < now-timedelta(hours=24),
                Campaign.kind.not_in(kinds))).order_by(CampaignRecipient.id).limit(10)
            .with_for_update(of=CampaignRecipient, skip_locked=True))).all())
        for recipient, created_at in expired:
            recipient.status = 'cancelled'
            recipient.error_code = 'news_expired' if created_at < now-timedelta(hours=24) else 'policy_disabled'
            changed(session, recipient, 'cancelled')
    if old_id is not None or scheduled_id is not None:
        await session.flush()
    campaign = await session.get(Campaign, campaign_id) if campaign_id is not None else None
    if campaign is not None and campaign.kind not in kinds:
        campaign.scan_complete = True
        campaign = None
    has_scheduled = bool(await session.scalar(select(CampaignRecipient.id).join(Campaign).where(
        CampaignRecipient.interface_bot_id == settings.interface_bot_id, CampaignRecipient.is_test == realm,
        CampaignRecipient.status == 'scheduled', Campaign.kind.in_(kinds),
        Campaign.created_at >= now-timedelta(hours=24)).limit(1))) if scheduled_id is not None else False
    if campaign is None and not has_scheduled:
        return False
    await preempt_recurring(session, settings, keyring)
    counts = []
    for statuses in [('scheduled',), ('queued', 'sending')]:
        window = select(CampaignRecipient.id).where(CampaignRecipient.interface_bot_id == settings.interface_bot_id,
            CampaignRecipient.is_test == realm, CampaignRecipient.status.in_(statuses)).limit(200).subquery()
        counts.append(select(func.count()).select_from(window).scalar_subquery())
    slots = max(0, 200-(await session.scalar(select(counts[0]+counts[1]))))
    created = []
    if campaign is not None and slots:
        options = by_kind['task' if campaign.kind == 'task' else 'clips']
        if options:
            # Read-only keyset fanout: a locked/hot user is not permanently
            # skipped. Unique(campaign,customer) makes resume/reset harmless.
            ids = list(await session.scalars(select(Customer.id).where(Customer.id > campaign.recipient_cursor,
                Customer.interface_bot_id == settings.interface_bot_id, Customer.is_test == realm,
                ~Customer.delivery_blocked).order_by(Customer.id).limit(min(RECIPIENT_BATCH, slots))))
            if ids:
                created = list(await session.scalars(insert(CampaignRecipient).values([dict(campaign_id=campaign.id, customer_id=ident,
                    interface_bot_id=settings.interface_bot_id, is_test=realm, template_id=options[0].id,
                    target='tasks' if campaign.kind == 'task' else 'authors:0', status='scheduled', created_at=now)
                    for ident in ids]).on_conflict_do_nothing(index_elements=['campaign_id', 'customer_id']).returning(CampaignRecipient)))
                for recipient in created:
                    changed(session, recipient, 'scheduled')
                campaign.recipient_cursor = ids[-1]
            else:
                campaign.scan_complete = True
    prior, prior_campaign = aliased(CampaignRecipient), aliased(Campaign)
    busy = select(prior.id).join(prior_campaign, prior_campaign.id == prior.campaign_id).where(
        prior.customer_id == CampaignRecipient.customer_id, prior.interface_bot_id == settings.interface_bot_id,
        prior.status.in_(('queued', 'sending')),
        or_(prior.status == 'sending', prior_campaign.kind != 'recurring')).exists()
    previous = select(prior.template_id).where(prior.customer_id == Customer.id,
        prior.attempted_at.is_not(None)).order_by(prior.attempted_at.desc()).limit(1).correlate(Customer)
    publications = select(CampaignPublication.resource_id).where(
        CampaignPublication.campaign_id == CampaignRecipient.campaign_id).correlate(CampaignRecipient)
    task = task_query(session, Customer, publications)
    scheduled = list((await session.execute(select(CampaignRecipient, Customer, Campaign,
        previous.scalar_subquery(), task.correlate(Customer, CampaignRecipient).scalar_subquery() if task is not None else literal(None),
        clip_query(Customer, publications).correlate(Customer, CampaignRecipient).scalar_subquery())
        .join(Campaign, Campaign.id == CampaignRecipient.campaign_id)
        .join(Customer, Customer.id == CampaignRecipient.customer_id).where(
        CampaignRecipient.interface_bot_id == settings.interface_bot_id, CampaignRecipient.is_test == realm,
        CampaignRecipient.status == 'scheduled', Campaign.kind.in_(kinds), ~busy).order_by(
            case((Campaign.kind == 'task', 0), else_=1), Campaign.created_at, CampaignRecipient.id).limit(RECIPIENT_BATCH)
        .with_for_update(of=CampaignRecipient, skip_locked=True))).all())
    customer_ids = [row[1].id for row in scheduled]
    if customer_ids:
        await preempt_recurring(session, settings, keyring, customer_ids)
    occupied = set(await session.scalars(select(CampaignRecipient.customer_id).where(
        CampaignRecipient.customer_id.in_(customer_ids),
        CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        CampaignRecipient.status.in_(('queued', 'sending'))))) if customer_ids else set()
    notices = []
    for recipient, user, current, previous_template, task_id, author_id in scheduled:
        if not await available(session, settings, user):
            recipient.status = 'cancelled'
            changed(session, recipient, 'cancelled')
            continue
        if user.id in occupied:
            continue
        target = (f'task:{task_id}' if task_id else None) if current.kind == 'task' else (f'author:{author_id}' if author_id else None)
        if not target:
            recipient.status = 'cancelled'
            changed(session, recipient, 'cancelled')
            continue
        options = by_kind['task' if current.kind == 'task' else 'clips']
        if not options:
            continue
        template = next((row for row in options if row.id > (previous_template or 0)), options[0])
        recipient.target = target
        notices.append((user, recipient, template, current.kind))
        occupied.add(user.id)
    await enqueue_notices(session, settings, keyring, notices)
    return bool(notices or has_scheduled or any(row.status == 'scheduled' for row in created))


async def tick(sessions, settings, keyring):
    if not enabled(settings):
        return False
    now = utcnow()
    async with sessions() as session, session.begin():
        await session.execute(text("SELECT set_config('statement_timeout','500ms',true), "
                                   "set_config('lock_timeout','50ms',true)"))
        # Keep the read phase free of implicit UPDATE/INSERT round trips. The
        # explicit flushes below still atomically persist the final decision.
        with session.no_autoflush:
            waiting = select(CampaignRecipient.id).where(
                CampaignRecipient.interface_bot_id == settings.interface_bot_id,
                CampaignRecipient.status.in_(('queued', 'sending'))).limit(200).subquery()
            policy_row = (await session.execute(select(CampaignPolicy,
                select(func.count()).select_from(waiting).scalar_subquery()).where(
                    CampaignPolicy.id == 1, CampaignPolicy.enabled)
                .with_for_update(of=CampaignPolicy, skip_locked=True))).first()
            if policy_row is None:
                return False
            policy, waiting_count = policy_row
            if not policy.enabled or policy.scan_due_at and policy.scan_due_at > now:
                return False
            policy.scan_due_at = now + timedelta(seconds=PLANNING_INTERVAL_SECONDS)
            await reconcile(session, settings, policy)
            if await news_tick(session, settings, keyring, policy, now):
                return True
            if waiting_count >= 200:
                return False
            from .circles_promotion_campaign import tick as promotion_tick
            if await promotion_tick(session, settings, keyring, waiting_count, now):
                return True
            realm = settings.payment_environment == 'test'
            recent_query = recurring_attempts(Customer.id, now).correlate(Customer)
            previous_query = select(CampaignRecipient).where(CampaignRecipient.customer_id == Customer.id,
                CampaignRecipient.attempted_at.is_not(None)).order_by(CampaignRecipient.attempted_at.desc()).limit(1).correlate(Customer)
            customer_row = (await session.execute(select(Customer, func.array(recent_query.scalar_subquery()),
                previous_query.with_only_columns(CampaignRecipient.target).scalar_subquery(),
                previous_query.with_only_columns(CampaignRecipient.template_id).scalar_subquery()).where(Customer.id > policy.recipient_cursor,
                Customer.is_test == realm, Customer.interface_bot_id == settings.interface_bot_id,
                ~Customer.delivery_blocked, Customer.last_activity_at <= now - IDLE,
                ~select(CampaignRecipient.id).where(CampaignRecipient.customer_id == Customer.id,
                    CampaignRecipient.interface_bot_id == settings.interface_bot_id,
                    CampaignRecipient.status.in_(('queued', 'sending'))).exists()).order_by(Customer.id).limit(1)
                .with_for_update(of=Customer, skip_locked=True))).first()
            if customer_row is None:
                policy.recipient_cursor = 0
                policy.scan_due_at = now + timedelta(seconds=60)
                return False
            user, recent, previous_target, previous_template = customer_row
            policy.recipient_cursor = user.id
            if len(recent) >= MAX_PER_DAY or recent and recent[0] > now - INTERVAL:
                return True
            previous = SimpleNamespace(target=previous_target, template_id=previous_template) if previous_template else None
            selected = None
            if selected is None and policy.recurring:
                bucket = int(now.timestamp()) // int(INTERVAL.total_seconds())
                recurring = (await session.execute(select(Campaign, select(CampaignRecipient.id).where(
                    CampaignRecipient.campaign_id == Campaign.id, CampaignRecipient.customer_id == user.id).exists())
                    .join(CampaignPublication).where(
                    CampaignPublication.interface_bot_id == settings.interface_bot_id,
                    CampaignPublication.is_test == realm, CampaignPublication.kind == 'recurring',
                    CampaignPublication.resource_id == bucket))).first()
                campaign, already_queued = recurring if recurring else (None, False)
                if campaign is None:
                    campaign = Campaign(interface_bot_id=settings.interface_bot_id, is_test=realm, kind='recurring', ready_at=now)
                    session.add(campaign)
                    await session.flush()
                    session.add(CampaignPublication(interface_bot_id=settings.interface_bot_id, is_test=realm,
                        kind='recurring', resource_id=bucket, campaign_id=campaign.id))
                if not already_queued:
                    if target := await target_for(session, user, campaign, previous.target if previous else None):
                        selected = campaign, target
            if selected is None:
                return True
            campaign, target = selected
            kind = 'repeat' if campaign.kind == 'recurring' else 'task' if campaign.kind == 'task' else 'clips'
            templates = list(await session.scalars(select(CampaignTemplate).where(
                CampaignTemplate.kind == kind, CampaignTemplate.enabled).order_by(CampaignTemplate.id)))
            if not templates:
                return True
            last = previous.template_id if previous else None
            template = next((t for t in templates if t.id > (last or 0)), templates[0])
            if template.id == last and len(templates) == 1:
                return True
            recipient = CampaignRecipient(campaign_id=campaign.id, customer_id=user.id,
                interface_bot_id=settings.interface_bot_id, is_test=realm, template_id=template.id, target=target)
            session.add(recipient)
            await session.flush()
            await enqueue_notices(session, settings, keyring, [(user, recipient, template, campaign.kind)])
            return True


async def reserve(session, settings, row, metadata):
    """Called in the outbox lease transaction immediately before its one HTTP attempt."""
    # Callbacks already own the customer lock. Never hold a recipient while
    # waiting for that customer: policy -> customer -> recipient is the order.
    customer_id = await session.scalar(select(CampaignRecipient.customer_id).where(
        CampaignRecipient.id == metadata.get('recipient_id'), CampaignRecipient.outbox_id == row.id,
        CampaignRecipient.interface_bot_id == origin(settings, row)))
    if customer_id is None:
        return 'cancel'
    policy = await session.get(CampaignPolicy, 1, with_for_update=True)
    user = await session.get(Customer, customer_id, with_for_update=True)
    recipient = await session.scalar(select(CampaignRecipient).where(
        CampaignRecipient.id == metadata.get('recipient_id'), CampaignRecipient.outbox_id == row.id,
        CampaignRecipient.customer_id == customer_id,
        CampaignRecipient.interface_bot_id == origin(settings, row)).with_for_update())
    if recipient is None:
        return 'cancel'
    if (not enabled(settings) or not policy or not policy.enabled
            or not await available(session, settings, user, recipient)):
        recipient.status = 'cancelled'
        changed(session, recipient, 'cancelled')
        return 'cancel'
    campaign = await session.get(Campaign, recipient.campaign_id)
    if campaign.kind != 'promotion' and not getattr(policy, {'task': 'new_tasks', 'clip': 'new_clips', 'recurring': 'recurring'}[campaign.kind]):
        recipient.status = 'cancelled'
        changed(session, recipient, 'cancelled')
        return 'cancel'
    now = utcnow()
    recurring = campaign.kind in {'recurring', 'promotion'}
    recent = list(await session.scalars(recurring_attempts(user.id, now))) if recurring else []
    due = max(now, policy.next_attempt_at or now)
    if recurring:
        due = max(due, user.last_activity_at + IDLE,
                  (recent[0] + INTERVAL) if recent else now,
                  (recent[-1] + timedelta(hours=24)) if len(recent) >= MAX_PER_DAY else now)
    if campaign.kind == 'promotion':
        from .circles_promotion_campaign import INTERVAL as PROMOTION_INTERVAL
        from .circles_promotion_campaign import latest_attempt
        last = await latest_attempt(session, campaign, user)
        if last:
            due = max(due, last + PROMOTION_INTERVAL)
    if due > now:
        row.status, row.lease_until, row.lease_token = 'pending', None, None
        row.due_at = due
        row.attempts = max(0, row.attempts - 1)
        return 'defer'
    policy.next_attempt_at = now + timedelta(seconds=1)
    if recurring:
        user.marketing_reserved_at = now
    recipient.status, recipient.attempted_at = 'sending', now
    session.add(CampaignAttempt(recipient_id=recipient.id, customer_id=user.id, at=now, is_recurring=recurring))
    changed(session, recipient, 'attempt')
    return 'send'


async def result(session, row, *, status, message_id=None, error_code=None):
    recipient = await session.scalar(select(CampaignRecipient).where(
        CampaignRecipient.outbox_id == row.id).with_for_update())
    if recipient is None:
        return
    recipient.status = status
    recipient.error_code = error_code
    if status == 'sent':
        recipient.sent_at, recipient.message_id = utcnow(), message_id
    changed(session, recipient, status)


async def handle_click(session, settings, user, event, data):
    parts = data.split(':')
    if len(parts) != 3 or parts[0] != 'campaign' or not parts[1].isdecimal() or parts[2] not in {'open', 'off'}:
        return None
    recipient = await session.get(CampaignRecipient, int(parts[1]), with_for_update=True)
    message = event.get('message') or {}
    if (not recipient or recipient.customer_id != user.id or recipient.interface_bot_id != settings.interface_bot_id
            or recipient.is_test != user.is_test or (message.get('chat') or {}).get('id') != user.telegram_id
            or recipient.status not in {'sent', 'unknown'}
            or (recipient.message_id is not None and message.get('message_id') != recipient.message_id)):
        return None
    if recipient.status == 'unknown':
        # A click proves user access, but is kept out of the confirmed-Telegram CTR denominator.
        if type(message.get('message_id')) is not int:
            return None
        recipient.message_id = message['message_id']
    if parts[2] == 'off':
        return 'notices'
    recipient.last_clicked_at = utcnow()
    if recipient.clicked_at is None:
        recipient.clicked_at = recipient.last_clicked_at
        changed(session, recipient, 'click' if recipient.status == 'sent' else 'click_after_unknown')
    else:
        changed(session, recipient, 'click_repeat')
    return recipient.target


async def attribute_order(session, settings, user, order):
    if not enabled(settings) or order.id is None:
        return
    click_at = func.coalesce(CampaignRecipient.last_clicked_at, CampaignRecipient.clicked_at)
    click = await session.scalar(select(CampaignRecipient).where(CampaignRecipient.customer_id == user.id,
        CampaignRecipient.interface_bot_id == settings.interface_bot_id, CampaignRecipient.is_test == user.is_test,
        click_at <= order.created_at,
        click_at >= order.created_at - timedelta(hours=24)).order_by(
            click_at.desc(), CampaignRecipient.id.desc()).limit(1))
    if click:
        await session.execute(insert(CampaignAttribution).values(order_id=order.id,
            recipient_id=click.id, clicked_at=click.last_clicked_at or click.clicked_at).on_conflict_do_nothing())
