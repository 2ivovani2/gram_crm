import pytest
from sqlalchemy import func, select
from test_circles import context

from gramly_partners import webhooks
from gramly_partners.models import InboxEvent, utcnow


def test_join_request_actor_uses_stable_user_id():
    assert webhooks.actor_id({'chat_join_request': {'from': {'id': 501}, 'user_chat_id': 999}}) == 501
    assert webhooks.actor_id({'chat_join_request': {'from': {'id': True}}}) is None


@pytest.mark.asyncio
async def test_join_request_ingress_is_authenticated_deduplicated_and_user_ordered(app, client):
    sessions, settings, _ = context(app)
    settings.interface_webhook_secret = 's' * 32
    app.include_router(webhooks.router)
    path = f'/webhooks/interfaces/{settings.interface_bot_id}'
    event = {'update_id': 700, 'chat_join_request': {'from': {'id': 501}, 'user_chat_id': 999,
        'chat': {'id': -10012, 'type': 'channel'}, 'date': int(utcnow().timestamp())}}
    assert (await client.post(path, json=event)).status_code == 403
    headers = {'X-Telegram-Bot-Api-Secret-Token': settings.interface_webhook_secret}
    for _ in range(2):
        assert (await client.post(path, headers=headers, json=event)).status_code == 200
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 1
        row = await session.scalar(select(InboxEvent))
        assert row.actor_telegram_id == 501 and row.interface_bot_id == settings.interface_bot_id


@pytest.mark.asyncio
@pytest.mark.parametrize('node', [[], {'from': []}, {'chat': []}])
async def test_join_request_ingress_rejects_malformed_objects(app, client, node):
    sessions, settings, _ = context(app)
    settings.interface_webhook_secret = 's' * 32
    app.include_router(webhooks.router)
    response = await client.post(f'/webhooks/interfaces/{settings.interface_bot_id}',
        headers={'X-Telegram-Bot-Api-Secret-Token': settings.interface_webhook_secret},
        json={'update_id': 701, 'chat_join_request': node})
    assert response.status_code == 400
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 0
