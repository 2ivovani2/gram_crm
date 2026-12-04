import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_circles import catalog, context, tap

from gramly_partners import circles_campaigns as campaigns
from gramly_partners import worker
from gramly_partners.circles_campaign_models import (
    Campaign,
    CampaignAttempt,
    CampaignAttribution,
    CampaignChange,
    CampaignPolicy,
    CampaignPublication,
    CampaignRecipient,
    CampaignTemplate,
)
from gramly_partners.circles_models import Customer, Order, Pack
from gramly_partners.models import Outbox, utcnow
from gramly_partners.telegram import TelegramError

pytestmark = pytest.mark.asyncio


async def setup(app, monkeypatch, actors=(301,)):
    sessions, settings, keys = context(app)
    settings.circles_campaigns_enabled = settings.circles_tasks_enabled = True
    settings.circles_direct_sales = settings.circles_conversion_enabled = True
    clip, author, *_ = await catalog(sessions)
    now = utcnow()
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now)
    async with sessions() as session, session.begin():
        session.add(CampaignPolicy(id=1, enabled=True, new_tasks=True, new_clips=True, recurring=True))
        session.add_all(CampaignTemplate(**row) for row in campaigns.seed_templates())
    for actor in actors:
        await tap(sessions, settings, keys, actor, at=now-timedelta(hours=1))
    async with sessions() as session, session.begin():
        await session.execute(update(Outbox).values(status='cancelled'))
    return sessions, settings, keys, now, clip, author


async def queued(sessions, keys):
    async with sessions() as session:
        recipient = await session.scalar(select(CampaignRecipient).order_by(CampaignRecipient.id.desc()).limit(1))
        row = await session.get(Outbox, recipient.outbox_id)
        return recipient, row, json.loads(keys.decrypt(row.payload_ciphertext))


async def reserve(sessions, settings, row, payload):
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id, with_for_update=True)
        return await campaigns.reserve(session, settings, stored, payload['_circles_notice'])


async def test_batch_publications_and_no_republish_or_historical_blast(app, monkeypatch):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch)
    async with sessions() as session, session.begin():
        await campaigns.record_publication(session, settings, 'clip', clip)
        await campaigns.record_publication(session, settings, 'clip', clip)
        await campaigns.record_publication(session, settings, 'clip', clip+1)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Campaign)) == 1
        assert await session.scalar(select(func.count()).select_from(CampaignPublication)) == 2
        assert await session.scalar(select(Campaign.ready_at)) == now
        assert not await session.scalar(select(CampaignRecipient.id))


async def test_ready_task_includes_users_inside_recurring_interval(app, monkeypatch):
    from gramly_partners.circles_models import Task

    sessions, settings, keys, now, *_ = await setup(app, monkeypatch, (301, 302))
    async with sessions() as session, session.begin():
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        users[0].marketing_reserved_at = now - timedelta(hours=1)
        # The boundary is eligible; reserve() still checks attempts and daily caps.
        users[1].marketing_reserved_at = now - campaigns.INTERVAL
        task = Task(title='Task', kind='channel', target=1, reward_kind='views', reward=1,
            published=True, is_test=users[1].is_test, channel_id=-100123, channel_url='https://t.me/example',
            channel_check_status='ready', channel_bot_id=settings.interface_bot_id)
        session.add(task)
        await session.flush()
        await campaigns.record_publication(session, settings, 'task', task.id)
        campaign = await session.scalar(select(Campaign))
        campaign.ready_at = now
        eligible_id = users[1].id
        task_id = task.id
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    assert recipient is not None
    assert recipient.customer_id == eligible_id and recipient.target == f'task:{task_id}'
    assert await reserve(sessions, settings, row, payload) == 'send'
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 2


async def test_recurring_round_clock_limit_and_template_rotation(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    assert 'нов' not in payload['text'].lower()
    assert len(payload['reply_markup']['inline_keyboard']) == 1
    assert await reserve(sessions, settings, row, payload) == 'send'
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id)
        await campaigns.result(session, stored, status='sent', message_id=100)
        stored.status = 'sent'
        (await session.get(CampaignPolicy,1)).scan_due_at = None
        (await session.get(CampaignPolicy,1)).recipient_cursor = 0
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 1
    later = now + timedelta(hours=4)
    monkeypatch.setattr(campaigns,'utcnow',lambda:later)
    async with sessions() as session, session.begin():
        (await session.get(CampaignPolicy,1)).scan_due_at = None
        (await session.get(CampaignPolicy,1)).recipient_cursor = 0
    assert await campaigns.tick(sessions,settings,keys)
    second, row2, payload2 = await queued(sessions,keys)
    assert second.id != recipient.id and second.template_id != recipient.template_id
    assert await reserve(sessions,settings,row2,payload2) == 'send'


async def test_actual_attempt_rechecks_shared_rate_idle_and_daily_cap(app, monkeypatch):
    sessions,settings,keys,now,*_ = await setup(app,monkeypatch,(301,302))
    assert await campaigns.tick(sessions,settings,keys)
    first,row1,payload1 = await queued(sessions,keys)
    monkeypatch.setattr(campaigns,'utcnow',lambda:now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    assert await campaigns.tick(sessions,settings,keys)
    second,row2,payload2 = await queued(sessions,keys)
    assert first.customer_id != second.customer_id
    results = await asyncio.gather(reserve(sessions,settings,row1,payload1),reserve(sessions,settings,row2,payload2))
    assert sorted(results) == ['defer','send']
    async with sessions() as session, session.begin():
        user = await session.get(Customer,second.customer_id)
        user.last_activity_at = now
    assert await reserve(sessions,settings,row2,payload2) == 'defer'
    async with sessions() as session, session.begin():
        user = await session.get(Customer,second.customer_id)
        user.last_activity_at = now-timedelta(hours=1)
        (await session.get(CampaignPolicy,1)).next_attempt_at = None
        session.add_all(CampaignAttempt(recipient_id=second.id,customer_id=second.customer_id,
            at=now-timedelta(hours=4*n+1)) for n in range(1,5))
    assert await reserve(sessions,settings,row2,payload2) == 'defer'


async def test_unknown_does_not_repeat_and_click_must_match_recipient(app, monkeypatch):
    sessions,settings,keys,now,*_ = await setup(app,monkeypatch,(301,302))
    assert await campaigns.tick(sessions,settings,keys)
    recipient,row,payload = await queued(sessions,keys)
    assert await reserve(sessions,settings,row,payload) == 'send'
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox,row.id)
        stored.status='unknown'
        await campaigns.result(session,stored,status='unknown',error_code='telegram_transport')
        user = await session.get(Customer,recipient.customer_id)
        forged={'message':{'chat':{'id':999},'message_id':10}}
        assert await campaigns.handle_click(session,settings,user,forged,f'campaign:{recipient.id}:open') is None
        event={'message':{'chat':{'id':user.telegram_id},'message_id':10}}
        assert await campaigns.handle_click(session,settings,user,event,f'campaign:{recipient.id}:open') == recipient.target
        assert await campaigns.handle_click(session,settings,user,event,f'campaign:{recipient.id}:open') == recipient.target
    async with sessions() as session:
        assert len(list(await session.scalars(select(CampaignChange).where(
            CampaignChange.recipient_id==recipient.id,CampaignChange.event=='click_after_unknown')))) == 1
        assert await session.scalar(select(CampaignRecipient.status).where(CampaignRecipient.id==recipient.id)) == 'unknown'


async def test_worker_preserves_unknown_and_success_receipts(app, monkeypatch):
    sessions,settings,keys,now,*_ = await setup(app,monkeypatch)
    assert await campaigns.tick(sessions,settings,keys)
    recipient,row,payload = await queued(sessions,keys)
    class Telegram:
        async def call(self,*args,**kwargs):
            raise TelegramError('telegram_transport',ambiguous=True)
    claim = await worker.claim(sessions,Outbox,settings.lease_seconds,lane='reply')
    assert claim and claim[0]==row.id
    with pytest.raises(TelegramError) as error:
        await worker.process_outbox(sessions,settings,Telegram(),keys,*claim)
    await worker.retry(sessions,Outbox,*claim,error.value,settings,keys)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient,recipient.id)).status=='unknown'
        assert (await session.get(Outbox,row.id)).status=='unknown'
        assert await session.scalar(select(func.count()).select_from(CampaignAttempt))==1
    assert await worker.claim(sessions,Outbox,settings.lease_seconds,lane='reply') is None


async def test_legacy_optout_opens_status_without_disabling_and_preserves_attribution(app, monkeypatch):
    sessions,settings,keys,now,*_ = await setup(app,monkeypatch)
    assert await campaigns.tick(sessions,settings,keys)
    recipient,row,payload = await queued(sessions,keys)
    async with sessions() as session, session.begin():
        stored=await session.get(Outbox,row.id)
        await campaigns.result(session,stored,status='sent',message_id=100)
        stored.status='sent'
        user=await session.get(Customer,recipient.customer_id)
        event={'message':{'chat':{'id':user.telegram_id},'message_id':100}}
        assert await campaigns.handle_click(session,settings,user,event,f'campaign:{recipient.id}:off')=='notices'
        user.opted_in=False
        session.add(Outbox(chat_id=user.telegram_id,method='sendMessage',payload_ciphertext=keys.encrypt('{}')))
        assert await campaigns.available(session,settings,user)
        user.opted_in=True
        assert await campaigns.handle_click(session,settings,user,event,f'campaign:{recipient.id}:open')==recipient.target
        order=Order(customer_id=user.id,pack_id=await session.scalar(select(Pack.id).limit(1)),
                    price_cents=100,kind='views',units=10,is_test=True,expires_at=now+timedelta(hours=1),
                    created_at=now+timedelta(seconds=1))
        session.add(order)
        await session.flush()
        assert await session.scalar(select(CampaignAttribution.recipient_id).where(
            CampaignAttribution.order_id == order.id)) == recipient.id
        await campaigns.attribute_order(session,settings,user,order)
        await campaigns.attribute_order(session,settings,user,order)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignAttribution))==1


async def test_success_receipt_callback_and_deleted_or_wrong_message(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    class Telegram:
        async def call(self, token, method, fields):
            assert method == 'sendMessage'
            assert '_circles_notice' not in fields and 'reply_markup' in fields
            return {'message_id': 123}
    claimed = await worker.claim(sessions, Outbox, settings.lease_seconds, lane='reply')
    assert claimed and claimed[0] == row.id
    await worker.process_outbox(sessions, settings, Telegram(), keys, *claimed)
    async with sessions() as session, session.begin():
        saved = await session.get(CampaignRecipient, recipient.id)
        assert saved.status == 'sent' and saved.message_id == 123 and saved.sent_at
        user = await session.get(Customer, saved.customer_id)
        wrong = {'message': {'chat': {'id': user.telegram_id}, 'message_id': 124}}
        assert await campaigns.handle_click(session, settings, user, wrong, f'campaign:{saved.id}:open') is None
        proper = {'message': {'chat': {'id': user.telegram_id}, 'message_id': 123}}
        assert await campaigns.handle_click(session, settings, user, proper, f'campaign:{saved.id}:open') == saved.target
        assert await campaigns.handle_click(session, settings, user, proper, f'campaign:{saved.id}:off') == 'notices'
        assert await session.scalar(select(func.count()).select_from(CampaignAttempt)) == 1


async def test_definite_failure_cooldown_does_not_compress_attempt_interval(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    class Telegram:
        async def call(self, *args, **kwargs):
            raise TelegramError('telegram_cooldown', retry_after=30)
    claimed = await worker.claim(sessions, Outbox, settings.lease_seconds, lane='reply')
    with pytest.raises(TelegramError) as error:
        await worker.process_outbox(sessions, settings, Telegram(), keys, *claimed)
    await worker.retry(sessions, Outbox, *claimed, error.value, settings, keys)
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now + timedelta(seconds=31))
    assert await reserve(sessions, settings, row, payload) == 'defer'
    async with sessions() as session:
        current = await session.get(Outbox, row.id)
        assert current.due_at >= now + timedelta(hours=4)
        assert (await session.get(CampaignRecipient, recipient.id)).status == 'queued'
        assert await session.scalar(select(func.count()).select_from(CampaignAttempt)) == 1


async def test_reconciles_cancelled_pending_without_replaying_or_blocking_retention(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    async with sessions() as session, session.begin():
        current = await session.get(Outbox, row.id)
        current.status, current.payload_ciphertext = 'cancelled', keys.encrypt('{}')
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now + timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        assert (await session.get(CampaignRecipient, recipient.id)).status == 'cancelled'
        await session.delete(await session.get(Outbox, row.id))
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, recipient.id)).outbox_id is None


async def test_callback_customer_lock_cannot_deadlock_marketing_reservation(app, monkeypatch):
    sessions, settings, keys, _, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    waiting_for_customer = asyncio.Event()
    original_get = AsyncSession.get

    async def observe_get(self, entity, ident, **kwargs):
        if entity is Customer and kwargs.get('with_for_update'):
            waiting_for_customer.set()
        return await original_get(self, entity, ident, **kwargs)

    monkeypatch.setattr(AsyncSession, 'get', observe_get)
    async with sessions() as session, session.begin():
        user = await session.get(Customer, recipient.customer_id, with_for_update=True)
        waiting_for_customer.clear()
        attempt = asyncio.create_task(reserve(sessions, settings, row, payload))
        await asyncio.wait_for(waiting_for_customer.wait(), 2)
        event = {'message': {'chat': {'id': user.telegram_id}, 'message_id': 123}}
        # Even a stale click locks its recipient. It must not wait behind a
        # sender that itself waits for this callback's customer lock.
        assert await asyncio.wait_for(campaigns.handle_click(session, settings, user, event,
            f'campaign:{recipient.id}:open'), 2) is None
    assert await asyncio.wait_for(attempt, 2) == 'send'


async def test_admin_policy_templates_idempotency_and_scope(app, client, monkeypatch):
    from gramly_partners import circles_admin
    app.include_router(circles_admin.router)
    sessions, settings, keys, _, *_ = await setup(app, monkeypatch)
    root = '/api/admin/v1/partners/circles/notifications'
    headers = {'X-Gramly-Partners-Admin-Secret': settings.admin_proxy_secret,
        'X-Authentik-Username': 'operator', 'X-Authentik-Groups': 'gramly-owners',
        'X-Gramly-Admin-Request': '1', 'Origin': settings.admin_origin}
    body = {'enabled': True, 'new_tasks': True, 'new_clips': False, 'recurring': True}
    assert (await client.get(root + '/policy')).status_code == 403
    response = await client.put(root + '/policy', json=body,
        headers={**headers, 'Idempotency-Key': 'campaign-policy-01'})
    assert response.status_code == 200 and response.json()['max_per_24h'] == 4
    assert response.json()['quiet_hours'] is None
    repeated = await client.put(root + '/policy', json=body,
        headers={**headers, 'Idempotency-Key': 'campaign-policy-01'})
    assert repeated.json() == response.json()
    templates = (await client.get(root + '/templates', headers=headers)).json()
    assert len(templates) == 12
    saved = await client.put(root + '/templates/1', headers={**headers, 'Idempotency-Key': 'campaign-template-01'},
        json={'message': 'Новое задание', 'rich_text': {'message': [{'type': 'bold', 'offset': 0, 'length': 5}]},
              'enabled': True})
    assert saved.status_code == 200 and saved.json()['message'] == 'Новое задание'
    assert saved.json()['rich_text']['message'][0]['type'] == 'bold'
    assert await campaigns.tick(sessions, settings, keys)
    recipient, *_ = await queued(sessions, keys)
    wrong_realm = 'false' if settings.payment_environment == 'test' else 'true'
    response = await client.get(root + f'/campaigns/{recipient.campaign_id}/recipients?is_test={wrong_realm}', headers=headers)
    assert response.status_code == 404


@pytest.mark.parametrize('padding', ['', ' \n\t'])
async def test_template_pack_emoji_uses_editor_trimmed_utf16_offsets(app, client, monkeypatch, padding):
    from gramly_partners import circles_admin
    from gramly_partners.circles_text import render_value
    from gramly_partners.telegram import Telegram
    app.include_router(circles_admin.router)
    sessions, settings, *_ = await setup(app, monkeypatch)
    headers = {'X-Gramly-Partners-Admin-Secret': settings.admin_proxy_secret,
        'X-Authentik-Username': 'operator', 'X-Authentik-Groups': 'gramly-owners',
        'X-Gramly-Admin-Request': '1', 'Origin': settings.admin_origin}

    async def call(self, token, method, data):
        assert sessions.kw['bind'].sync_engine.pool.checkedout() == 0
        assert token == settings.interface_bot_token and method == 'getCustomEmojiStickers'
        assert data == {'custom_emoji_ids': ['123456789']}
        return [{'custom_emoji_id': '123456789', 'emoji': '😀'}]

    monkeypatch.setattr(Telegram, 'call', call)
    body = {'message': padding + '😀 Привет\nЕщё кружки' + padding, 'enabled': True,
        'rich_text': {'message': [{'type': 'custom_emoji', 'offset': 0, 'length': 2,
            'custom_emoji_id': '123456789'}, {'type': 'bold', 'offset': 3, 'length': 6}]}}
    path = '/api/admin/v1/partners/circles/notifications/templates/1'
    response = await client.put(path, headers={**headers, 'Idempotency-Key': 'template-pack-valid'}, json=body)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['message'] == '😀 Привет\nЕщё кружки'
    assert render_value(saved['message'], saved['rich_text']['message']).startswith(
        '<tg-emoji emoji-id="123456789">😀</tg-emoji> <b>Привет</b>')
    invalid = {**body, 'message': padding + '😈 Привет\nЕщё кружки' + padding}
    response = await client.put(path, headers={**headers, 'Idempotency-Key': 'template-pack-invalid'}, json=invalid)
    assert response.status_code == 422
    async with sessions() as session:
        row = await session.get(CampaignTemplate, 1)
        assert row.message == saved['message'] and row.rich_text == saved['rich_text']


async def test_campaign_recipient_route_uses_actual_analytics_permission(app, client, monkeypatch):
    from gramly_partners import auth, circles_admin
    app.include_router(circles_admin.router)
    sessions, settings, keys, _, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, *_ = await queued(sessions, keys)
    permissions = {'content.view'}

    async def identity(*args):
        return auth.AdminIdentity('reader', permissions=frozenset(permissions))

    monkeypatch.setattr(auth, 'sso_identity', identity)
    realm = str(settings.payment_environment == 'test').lower()
    root = '/api/admin/v1/partners/circles/notifications'
    route = root + f'/campaigns/{recipient.campaign_id}/recipients?is_test={realm}'
    assert (await client.get(route)).status_code == 403
    permissions.clear()
    permissions.add('analytics.view')
    response = await client.get(route)
    assert response.status_code == 200 and len(response.json()['items']) == 1
    assert (await client.get(root + '/templates')).status_code == 403


async def test_recurring_rotates_task_content_and_store_without_starvation(app, monkeypatch):
    from gramly_partners.circles_models import Task
    sessions, settings, _, _, *_ = await setup(app, monkeypatch)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views = user.trial_remaining = 0
        task = Task(title='Task', kind='channel', target=1, reward_kind='views', reward=1,
            published=True, is_test=user.is_test, channel_id=-100123, channel_url='https://t.me/example',
            channel_check_status='ready', channel_bot_id=settings.interface_bot_id)
        session.add(task)
        await session.flush()
        campaign = Campaign(kind='recurring', interface_bot_id=settings.interface_bot_id, is_test=user.is_test,
                            ready_at=utcnow())
        targets = []
        previous = None
        for _ in range(4):
            previous = await campaigns.target_for(session, user, campaign, previous)
            targets.append(previous.split(':')[0])
        assert targets == ['task', 'author', 'shop', 'task']


@pytest.mark.parametrize('attempted,expected', [(False, 'cancelled'), (True, 'unknown')])
async def test_retention_before_reconciliation_cannot_block_future_campaigns(app, monkeypatch, attempted, expected):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    if attempted:
        assert await reserve(sessions, settings, row, payload) == 'send'
    async with sessions() as session, session.begin():
        (await session.get(CampaignPolicy, 1)).enabled = False
        stored = await session.get(Outbox, row.id)
        stored.status = 'cancelled'
        await session.flush()
        await session.delete(stored)
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now + timedelta(hours=5))
    async with sessions() as session, session.begin():
        policy = await session.get(CampaignPolicy, 1)
        policy.enabled, policy.recipient_cursor, policy.scan_due_at = True, 0, None
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, recipient.id)).status == expected
        newer = list(await session.scalars(select(CampaignRecipient).where(
            CampaignRecipient.id != recipient.id, CampaignRecipient.customer_id == recipient.customer_id)))
        assert len(newer) == 1 and newer[0].status == 'queued'


@pytest.mark.parametrize('cold', [True, False])
async def test_scheduler_uses_bounded_round_trips_without_implicit_read_phase_flushes(app, monkeypatch, cold):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch, (301, 302))
    if not cold:
        assert await campaigns.tick(sessions, settings, keys)
        monkeypatch.setattr(campaigns, 'utcnow', lambda: now + timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    statements = []
    engine = sessions.kw['bind'].sync_engine

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sql_event.listen(engine, 'before_cursor_execute', capture)
    try:
        assert await campaigns.tick(sessions, settings, keys)
    finally:
        sql_event.remove(engine, 'before_cursor_execute', capture)
    print(json.dumps({'scheduler_cold': cold, 'round_trips': len(statements)}), flush=True)
    assert len(statements) <= (16 if cold else 15), statements
    # No policy UPDATE is allowed to split the read phase before selecting a
    # customer/target. The policy and delivery limits remain locked atomically.
    update_position = next(index for index, statement in enumerate(statements)
        if statement.startswith('UPDATE circles_campaign_policy'))
    customer_position = next(index for index, statement in enumerate(statements)
        if 'FROM circles_customer' in statement)
    assert update_position > customer_position


async def test_reconciliation_sweeps_past_200_healthy_rows_and_scopes_bot_realm(app, monkeypatch):
    sessions, settings, keys, now, _, author = await setup(app, monkeypatch)
    async with sessions() as session, session.begin():
        groups = []
        for bot, realm, count in [(settings.interface_bot_id + 7, True, 1),
                                  (settings.interface_bot_id, False, 1),
                                  (settings.interface_bot_id, True, 201)]:
            campaign = Campaign(interface_bot_id=bot, is_test=realm, kind='recurring', ready_at=now)
            users = [Customer(telegram_id=500000+sum(len(group) for group in groups)+i,
                interface_bot_id=bot, is_test=realm, last_activity_at=now-timedelta(hours=1)) for i in range(count)]
            session.add_all([campaign, *users])
            await session.flush()
            rows = [Outbox(chat_id=user.telegram_id, interface_bot_id=bot, method='sendMessage',
                payload_ciphertext=keys.encrypt('{}'), status='pending' if count > 1 and i < 200 else 'cancelled')
                for i, user in enumerate(users)]
            session.add_all(rows)
            await session.flush()
            recipients = [CampaignRecipient(campaign_id=campaign.id, customer_id=user.id,
                interface_bot_id=bot, is_test=realm, template_id=9, target=f'author:{author}', outbox_id=row.id)
                for user, row in zip(users, rows, strict=True)]
            session.add_all(recipients)
            await session.flush()
            groups.append([row.id for row in recipients])
        wrong_bot, wrong_realm, current = groups
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(CampaignPolicy, 1)).reconcile_cursor == current[199]
        assert (await session.get(CampaignRecipient, current[200])).status == 'queued'
    # A new transaction/session reads the durable cursor: a healthy prefix must
    # not hide the terminal record behind it, including after a worker restart.
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, current[200])).status == 'cancelled'
        untouched = [(await session.get(CampaignRecipient, ident)).status for ident in [*wrong_bot, *wrong_realm]]
        assert untouched == ['queued', 'queued']
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=2*(campaigns.PLANNING_INTERVAL_SECONDS+1)))
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(CampaignPolicy, 1)).reconcile_cursor == 0


async def test_reconciliation_plan_probes_only_recipient_outbox_ids(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch)
    async with sessions() as session, session.begin():
        for offset in range(0, 5000, 500):
            await session.execute(insert(Outbox), [{'chat_id': 900000+i, 'interface_bot_id': settings.interface_bot_id,
                'method': 'answerCallbackQuery', 'payload_ciphertext': keys.encrypt('{}')} for i in range(offset, offset+500)])
    assert await campaigns.tick(sessions, settings, keys)
    recipient, *_ = await queued(sessions, keys)
    queries = []
    engine = sessions.kw['bind'].sync_engine

    def capture(connection, cursor, statement, parameters, context, executemany):
        if 'LATERAL' in statement:
            queries.append((statement, parameters))

    sql_event.listen(engine, 'before_cursor_execute', capture)
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    try:
        await campaigns.tick(sessions, settings, keys)
    finally:
        sql_event.remove(engine, 'before_cursor_execute', capture)
    assert len(queries) == 1
    async with sessions() as session, session.begin():
        connection = await session.connection()
        plan = (await connection.exec_driver_sql('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + queries[0][0], queries[0][1])).scalar_one()
        assert (await session.get(CampaignRecipient, recipient.id)).status == 'queued'
    if isinstance(plan, str):
        plan = json.loads(plan)

    def nodes(node):
        yield node
        for child in node.get('Plans', []):
            yield from nodes(child)

    probes = [node for node in nodes(plan[0]['Plan']) if node.get('Relation Name') == 'partners_outbox']
    diagnostics = [{key: node.get(key) for key in ('Node Type', 'Index Cond', 'Actual Rows', 'Actual Loops', 'Shared Hit Blocks')}
                   for node in probes]
    print(json.dumps({'unrelated_outbox_rows': 5000, 'recipient_candidates': 1, 'outbox_probes': diagnostics}), flush=True)
    assert probes and all(node['Node Type'] in {'Index Scan', 'Index Only Scan', 'Bitmap Heap Scan'}
                          and any(child.get('Index Name') == 'partners_outbox_pkey' and child.get('Index Cond')
                                  for child in nodes(node)) for node in probes), diagnostics
    assert sum(node['Actual Rows'] * node['Actual Loops'] for node in probes) <= 1, diagnostics


async def test_planner_cadence_is_durable_and_independent_of_delivery_rate(app, monkeypatch):
    sessions, settings, keys, now, *_ = await setup(app, monkeypatch, (301, 302))
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        policy = await session.get(CampaignPolicy, 1)
        assert policy.scan_due_at == now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS)
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 1
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS)-timedelta(milliseconds=1))
    assert not await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 1
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS))
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 2


async def test_news_bypasses_idle_optin_and_recurring_quota_but_keeps_global_rate(app, monkeypatch):
    sessions, settings, keys, now, clip, author = await setup(app, monkeypatch, (301, 302))
    async with sessions() as session, session.begin():
        users = list(await session.scalars(select(Customer).order_by(Customer.id)))
        historical = Campaign(interface_bot_id=settings.interface_bot_id, is_test=True, kind='recurring', ready_at=now)
        session.add(historical)
        await session.flush()
        for user in users:
            user.last_activity_at, user.opted_in, user.marketing_reserved_at = now, False, now
            receipt = CampaignRecipient(campaign_id=historical.id, customer_id=user.id,
                interface_bot_id=settings.interface_bot_id, is_test=True, template_id=9,
                target=f'author:{author}', status='sent', attempted_at=now-timedelta(hours=1))
            session.add(receipt)
            await session.flush()
            session.add_all(CampaignAttempt(recipient_id=receipt.id, customer_id=user.id, is_recurring=True,
                at=now-timedelta(hours=1+4*i)) for i in range(4))
        await campaigns.record_publication(session, settings, 'clip', clip)
        news_id = await session.scalar(select(Campaign.id).where(Campaign.kind == 'clip'))
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        receipts = list(await session.scalars(select(CampaignRecipient).where(
            CampaignRecipient.campaign_id == news_id).order_by(CampaignRecipient.id)))
        rows = [await session.get(Outbox, receipt.outbox_id) for receipt in receipts]
    assert len(rows) == 2 and all(row is not None for row in rows)
    payloads = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows]
    assert await reserve(sessions, settings, rows[0], payloads[0]) == 'send'
    assert await reserve(sessions, settings, rows[1], payloads[1]) == 'defer'
    async with sessions() as session:
        assert (await session.get(Outbox, rows[1].id)).due_at == now+timedelta(seconds=1)
        assert list(await session.scalars(campaigns.recurring_attempts(receipts[0].customer_id, now))) == [
            now-timedelta(hours=1+4*i) for i in range(4)]
        assert await session.scalar(select(CampaignAttempt.is_recurring).where(
            CampaignAttempt.recipient_id == receipts[0].id)) is False
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=1))
    assert await reserve(sessions, settings, rows[1], payloads[1]) == 'send'


async def test_news_preempts_definite_recurring_retry_without_erasing_attempt(app, monkeypatch):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    old, row, payload = await queued(sessions, keys)
    assert await reserve(sessions, settings, row, payload) == 'send'
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id)
        stored.status, stored.lease_token, stored.attempts = 'processing', 'known-retry', 1
    await worker.retry(sessions, Outbox, row.id, 'known-retry',
        TelegramError('telegram_cooldown', retry_after=3), settings, keys)
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id)
        stored.due_at = now+timedelta(hours=4)
        await campaigns.record_publication(session, settings, 'clip', clip)
    assert await campaigns.tick(sessions, settings, keys)
    news, new_row, new_payload = await queued(sessions, keys)
    assert news.id != old.id and new_row.due_at < now+timedelta(minutes=1)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, old.id)).status == 'cancelled'
        assert (await session.get(Outbox, row.id)).status == 'cancelled'
        assert await session.scalar(select(func.count()).select_from(CampaignAttempt)) == 1
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=2))
    assert await reserve(sessions, settings, new_row, new_payload) == 'send'


async def test_scheduled_news_survives_processing_recurring_then_promotes_once(app, monkeypatch):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    old, row, _ = await queued(sessions, keys)
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id)
        stored.status, stored.lease_token = 'processing', 'in-flight'
        await campaigns.record_publication(session, settings, 'clip', clip)
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        scheduled = await session.scalar(select(CampaignRecipient).where(CampaignRecipient.status == 'scheduled'))
        assert scheduled is not None and scheduled.outbox_id is None
        assert (await session.get(Outbox, row.id)).status == 'processing'
    async with sessions() as session, session.begin():
        stored = await session.get(Outbox, row.id)
        stored.status, stored.lease_token = 'unknown', None
        await campaigns.result(session, stored, status='unknown')
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        saved = await session.get(CampaignRecipient, scheduled.id)
        assert saved.status == 'queued' and saved.outbox_id is not None
        assert (await session.get(CampaignRecipient, old.id)).status == 'unknown'
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 2


async def test_news_attempts_never_consume_recurring_quota_even_legacy_true(app, monkeypatch):
    sessions, settings, keys, now, _, author = await setup(app, monkeypatch)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.marketing_reserved_at = now
        old_news = Campaign(interface_bot_id=settings.interface_bot_id, is_test=True,
            kind='clip', ready_at=now, scan_complete=True)
        session.add(old_news)
        await session.flush()
        receipt = CampaignRecipient(campaign_id=old_news.id, customer_id=user.id,
            interface_bot_id=settings.interface_bot_id, is_test=True, template_id=5,
            target=f'author:{author}', status='sent', attempted_at=now)
        session.add(receipt)
        await session.flush()
        session.add_all(CampaignAttempt(recipient_id=receipt.id, customer_id=user.id,
            at=now-timedelta(hours=i), is_recurring=True) for i in range(4))
    assert await campaigns.tick(sessions, settings, keys)
    _, row, payload = await queued(sessions, keys)
    assert await reserve(sessions, settings, row, payload) == 'send'


async def test_news_fanout_is_batched_resumable_and_single_template_does_not_stall(app, monkeypatch):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch, tuple(range(301, 326)))
    async with sessions() as session, session.begin():
        await session.execute(update(CampaignTemplate).where(CampaignTemplate.kind == 'clips',
            CampaignTemplate.id != 5).values(enabled=False))
        await campaigns.record_publication(session, settings, 'clip', clip)
    assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == campaigns.RECIPIENT_BATCH
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient).where(
            CampaignRecipient.outbox_id.is_not(None))) == campaigns.RECIPIENT_BATCH
    for step in range(1, 25 // campaigns.RECIPIENT_BATCH):
        monkeypatch.setattr(campaigns, 'utcnow', lambda step=step: now+timedelta(seconds=step*(campaigns.PLANNING_INTERVAL_SECONDS+1)))
        assert await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignRecipient)) == 25
        assert await session.scalar(select(func.count()).select_from(CampaignChange).where(
            CampaignChange.event == 'scheduled')) == 25


async def test_disabled_scheduled_news_releases_capacity_and_does_not_replay(app, monkeypatch):
    sessions, settings, keys, now, _, author = await setup(app, monkeypatch)
    assert await campaigns.tick(sessions, settings, keys)
    recurring, recurring_outbox, _ = await queued(sessions, keys)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        task_campaign = Campaign(interface_bot_id=settings.interface_bot_id, is_test=True,
            kind='task', ready_at=now, scan_complete=True)
        session.add(task_campaign)
        await session.flush()
        receipt = CampaignRecipient(campaign_id=task_campaign.id, customer_id=user.id,
            interface_bot_id=settings.interface_bot_id, is_test=True, template_id=1,
            target=f'author:{author}', status='scheduled')
        session.add(receipt)
        await session.flush()
        ident = receipt.id
        policy = await session.get(CampaignPolicy, 1)
        policy.new_tasks, policy.scan_due_at = False, None
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        row = await session.get(CampaignRecipient, ident)
        assert row.status == 'cancelled' and row.error_code == 'policy_disabled' and row.outbox_id is None
        assert (await session.get(CampaignRecipient, recurring.id)).status == 'queued'
        assert (await session.get(Outbox, recurring_outbox.id)).status == 'pending'
        (await session.get(CampaignPolicy, 1)).new_tasks = True
    monkeypatch.setattr(campaigns, 'utcnow', lambda: now+timedelta(seconds=campaigns.PLANNING_INTERVAL_SECONDS+1))
    await campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, ident)).status == 'cancelled'


@pytest.mark.parametrize('kind', ['clip', 'task'])
async def test_news_batch_keeps_each_recipient_payload_and_bounds_sql(app, monkeypatch, kind):
    from gramly_partners.circles_models import ClipAccess, Task, TaskChannelClaim

    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch, range(301, 311))
    async with sessions() as session, session.begin():
        owner = await session.scalar(select(Customer).order_by(Customer.id).limit(1))
        if kind == 'clip':
            session.add(ClipAccess(customer_id=owner.id, clip_id=clip, access_kind='permanent'))
            resource_id = clip
        else:
            task = Task(title='Task', kind='channel', target=1, reward_kind='views', reward=1,
                published=True, is_test=True, channel_id=-100123, channel_url='https://t.me/example',
                channel_check_status='ready', channel_bot_id=settings.interface_bot_id)
            session.add(task)
            await session.flush()
            session.add(TaskChannelClaim(customer_id=owner.id, channel_id=task.channel_id, task_id=task.id, reward=1))
            resource_id = task.id
        await campaigns.record_publication(session, settings, kind, resource_id)
        owned_id = owner.id
    engine = sessions.kw['bind'].sync_engine
    for step in range(2):
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany, statements=statements):
            statements.append(statement)

        monkeypatch.setattr(campaigns, 'utcnow', lambda step=step: now + timedelta(seconds=step*6))
        sql_event.listen(engine, 'before_cursor_execute', capture)
        try:
            assert await campaigns.tick(sessions, settings, keys)
        finally:
            sql_event.remove(engine, 'before_cursor_execute', capture)
        assert len(statements) <= 30, statements
    async with sessions() as session:
        rows = (await session.execute(select(CampaignRecipient, Outbox, Customer)
            .join(Outbox, Outbox.id == CampaignRecipient.outbox_id)
            .join(Customer, Customer.id == CampaignRecipient.customer_id))).all()
        assert len(rows) == 9
        for recipient, row, user in rows:
            payload = json.loads(keys.decrypt(row.payload_ciphertext))
            assert row.chat_id == payload['chat_id'] == user.telegram_id
            assert payload['_circles_notice']['recipient_id'] == recipient.id
            assert user.id != owned_id
            assert recipient.status == 'queued' and recipient.target.startswith('author:' if kind == 'clip' else 'task:')
            assert await session.scalar(select(CampaignChange.id).where(
                CampaignChange.recipient_id == recipient.id, CampaignChange.event == 'queued'))
