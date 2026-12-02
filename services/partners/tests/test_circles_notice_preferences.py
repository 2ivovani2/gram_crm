import json

import pytest
from sqlalchemy import select
from test_circles import context, tap

from gramly_partners.circles_models import Customer
from gramly_partners.models import Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def test_campaign_profile_has_no_toggle_and_old_off_button_cannot_disable(app):
    sessions, settings, keys = context(app)
    settings.circles_campaigns_enabled = settings.circles_direct_sales = True
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        (await session.scalar(select(Customer))).opted_in = False
    await tap(sessions, settings, keys, 301, 'profile')
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert user.opted_in
        rows = list(await session.scalars(select(Outbox).where(Outbox.method == 'sendMessage').order_by(Outbox.id)))
        profile = next(json.loads(keys.decrypt(row.payload_ciphertext)) for row in reversed(rows)
                       if '<b>Профиль</b>' in json.loads(keys.decrypt(row.payload_ciphertext)).get('text', ''))
        buttons = [button for row in profile['reply_markup']['inline_keyboard'] for button in row]
        assert not any('notices' in button.get('callback_data', '') for button in buttons)
    await tap(sessions, settings, keys, 301, 'notices:off')
    async with sessions() as session:
        assert (await session.scalar(select(Customer))).opted_in
        row = await session.scalar(select(Outbox).where(Outbox.method == 'sendMessage').order_by(Outbox.id.desc()).limit(1))
        message = json.loads(keys.decrypt(row.payload_ciphertext))
        assert 'Уведомления включены' in message['text']
        assert not any('notices:' in button.get('callback_data', '')
                       for row in message.get('reply_markup', {}).get('inline_keyboard', []) for button in row)


async def test_scheduled_news_are_reported_as_queued_not_as_delivered():
    from gramly_partners.circles_engagement_analytics import notice_report, recipient_counts

    fact = {'campaign_id': 1, 'kind': 'task', 'status': 'scheduled', 'sent_at': None,
            'message_id': None, 'clicked_at': None}
    counts, _ = recipient_counts(fact)
    assert counts['eligible'] == counts['queued'] == 1
    assert counts['sent'] == counts['clicked'] == counts['unknown'] == 0
    _, summary = notice_report([{'recipients': {'1': fact}}], utcnow())
    assert summary['eligible'] == summary['queued'] == 1
    assert summary['sent'] == summary['clicked'] == 0


async def test_worker_removes_toggle_from_previously_queued_notification(app, monkeypatch):
    from test_circles_campaigns import queued, setup

    from gramly_partners import circles_campaigns, worker
    from gramly_partners.circles_campaign_models import CampaignRecipient

    sessions, settings, keys, *_ = await setup(app, monkeypatch)
    assert await circles_campaigns.tick(sessions, settings, keys)
    recipient, row, payload = await queued(sessions, keys)
    payload['reply_markup']['inline_keyboard'].append([
        {'text': 'Old toggle', 'callback_data': f'circles:campaign:{recipient.id}:off'}])
    async with sessions() as session, session.begin():
        (await session.get(Outbox, row.id)).payload_ciphertext = keys.encrypt(json.dumps(payload))
    sent = []

    class Telegram:
        async def call(self, _token, method, payload=None, **_kwargs):
            assert method == 'sendMessage'
            sent.append(payload)
            return {'message_id': 120}

    claim = await worker.claim(sessions, Outbox, settings.lease_seconds, lane='reply')
    assert claim and claim[0] == row.id
    await worker.process_outbox(sessions, settings, Telegram(), keys, *claim)
    assert len(sent) == 1
    assert not any(button.get('callback_data', '').endswith(':off')
                   for buttons in sent[0]['reply_markup']['inline_keyboard'] for button in buttons)
    async with sessions() as session:
        assert (await session.get(CampaignRecipient, recipient.id)).status == 'sent'
