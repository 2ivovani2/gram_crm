import html
import json
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from gramly_partners import required_channel
from gramly_partners.bot import main_buttons, owner_event
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import Outbox, OwnerState, utcnow
from gramly_partners.owner_ui import section_pages, split_plain, ui_data
from gramly_partners.telegram import Telegram, TelegramError
from gramly_partners.worker import claim, process_outbox, retry


def test_sections_escape_content_and_preserve_unicode_under_budget():
    body = '<script>&"' + '🐊🧭\n' * 3500
    pages = section_pages('A < B', body, 'Описание')
    assert len(pages) > 1
    assert '<script>' not in ''.join(pages)
    reconstructed = ''.join(html.unescape(re.search(r'<blockquote>(.*?)</blockquote>', page, re.S)[1]) for page in pages)
    assert reconstructed == body
    assert all(len(html.unescape(re.sub(r'<[^>]+>', '', page)).encode('utf-16-le')) // 2 < 3500 for page in pages)
    assert ''.join(split_plain(body)) == body


class ScreenTelegram:
    def __init__(self, sessions):
        self.sessions = sessions
        self.calls = []
        self.next_id = 1000
        self.missing = False

    async def call(self, token, method, payload=None, **kwargs):
        # This engine belongs only to this test; Telegram must not hold a DB transaction.
        assert self.sessions.kw['bind'].pool.checkedout() == 0
        self.calls.append((method, payload))
        if method == 'editMessageText' and self.missing:
            self.missing = False
            raise TelegramError('edit_target_missing')
        if method in {'sendMessage', 'sendPhoto'}:
            self.next_id += 1
            return {'message_id': self.next_id}
        if method == 'editMessageText':
            return {'message_id': payload['message_id']}
        return True


async def dispatch(app, keys, value='/start', *, callback=None, message_id=7, telegram=None, membership=None):
    update = {'update_id': message_id, 'message': {'message_id': message_id, 'from': {'id': 101},
              'chat': {'id': 101, 'type': 'private'}, 'text': value}}
    if callback is not None:
        update = {'update_id': message_id, 'callback_query': {'id': str(message_id), 'from': {'id': 101},
                  'data': callback, 'message': {'message_id': message_id, 'chat': {'id': 101, 'type': 'private'}}}}
    async with app.state.sessions() as session, session.begin():
        await owner_event(session, app.state.settings, keys, telegram, update, membership)


async def drain(app, keys, telegram):
    for _ in range(30):
        item = await claim(app.state.sessions, Outbox, 60, lane='reply')
        if item is None:
            return
        await process_outbox(app.state.sessions, app.state.settings, telegram, keys, *item)
    pytest.fail('Owner outbox did not drain')


async def action(app, route):
    async with app.state.sessions() as session:
        ui = ui_data(await session.get(OwnerState, 1))
        return next(token for token, value in ui['actions'].items() if value == route), ui['message_id']


async def test_faq_documents_navigation(app):
    app.state.settings.legal_documents_enabled = True
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys)
    await drain(app, keys, telegram)
    for route in ('faq', 'documents'):
        token, anchor = await action(app, route)
        await dispatch(app, keys, callback=token, message_id=anchor)
        await drain(app, keys, telegram)
    screen = next(payload for method, payload in reversed(telegram.calls) if method == 'editMessageText')
    assert '/partners/privacy.html' in screen['text']
    assert '/partners/terms.html' in screen['text']
    assert await action(app, 'faq')


async def test_one_anchor_navigation_cleanup_and_missing_message_recovery(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    app.state.settings.view_bot_username = 'view_test_bot'
    await dispatch(app, keys)
    await drain(app, keys, telegram)
    first = (await action(app, 'programs'))[1]
    for route in ('programs', 'category:adult', 'program:1', 'connect:1', 'menu', 'faq', 'menu'):
        token, anchor = await action(app, route)
        await dispatch(app, keys, callback=token, message_id=anchor)
        await drain(app, keys, telegram)
    assert [method for method, _ in telegram.calls].count('sendMessage') == 1
    assert [method for method, _ in telegram.calls].count('editMessageText') == 7
    assert any(method == 'deleteMessage' and payload['message_id'] == 7 for method, payload in telegram.calls)
    buttons = main_buttons(app.state.settings)['inline_keyboard']
    links = [button for row in buttons for button in row if 'url' in button]
    assert len(links) == 2 and all('web_app' not in button for button in links)
    assert any('web_app' in button for row in buttons for button in row)
    telegram.missing = True
    token, anchor = await action(app, 'programs')
    await dispatch(app, keys, callback=token, message_id=anchor)
    await drain(app, keys, telegram)
    assert (await action(app, 'menu'))[1] != first
    assert any(method == 'deleteMessage' and payload['message_id'] == first for method, payload in telegram.calls)


async def test_stale_connection_callback_never_changes_current_form(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys)
    await drain(app, keys, telegram)
    await dispatch(app, keys, callback='connect:1', message_id=1)
    await drain(app, keys, telegram)
    async with app.state.sessions() as session:
        assert (await session.get(OwnerState, 1)).step == 'menu'


async def test_superseded_screens_cancel_and_only_latest_screen_is_sent(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys)
    await dispatch(app, keys, value='/start', message_id=8)
    await drain(app, keys, telegram)
    assert sum(method == 'sendMessage' for method, _ in telegram.calls) == 1
    async with app.state.sessions() as session:
        assert any(row.status == 'cancelled' for row in await session.scalars(select(Outbox)))


async def test_unknown_initial_send_is_never_replayed(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    await dispatch(app, keys)
    class Unknown(ScreenTelegram):
        async def call(self, token, method, payload=None, **kwargs):
            if method == 'sendMessage':
                raise TelegramError('telegram_transport', retry_after=5, ambiguous=True)
            return await super().call(token, method, payload, **kwargs)
    telegram = Unknown(app.state.sessions)
    while True:
        item = await claim(app.state.sessions, Outbox, 60, lane='reply')
        if not item:
            break
        try:
            await process_outbox(app.state.sessions, app.state.settings, telegram, keys, *item)
        except TelegramError as error:
            await retry(app.state.sessions, Outbox, *item, error, app.state.settings, keys)
    async with app.state.sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == 'sendMessage'))
        assert row.status == 'unknown'
        assert not ui_data(await session.get(OwnerState, 1)).get('message_id')
    assert await claim(app.state.sessions, Outbox, 60, lane='reply') is None


async def test_membership_cache_force_and_grace_match_hello(app):
    settings = app.state.settings
    settings.required_channel_id = -100987654
    class MembershipTelegram(ScreenTelegram):
        status = 'member'
        unavailable = False
        async def call(self, token, method, payload=None, **kwargs):
            assert self.sessions.kw['bind'].pool.checkedout() == 0
            self.calls.append((method, payload))
            if self.unavailable:
                raise TelegramError('telegram_unavailable', retry_after=5)
            return {'status': self.status, 'is_member': self.status == 'restricted'}
    telegram = MembershipTelegram(app.state.sessions)
    async def check(force=False):
        return await required_channel.check_membership(app.state.sessions, settings, telegram, 101, force=force)
    assert (await check())['allowed']
    assert (await check())['allowed'] and len(telegram.calls) == 1
    telegram.status = 'left'
    assert not (await check(True))['allowed']
    telegram.unavailable = True
    assert not (await check(True))['allowed']
    telegram.unavailable, telegram.status = False, 'restricted'
    assert (await check(True))['allowed']
    telegram.unavailable = True
    result = await check(True)
    assert result['allowed'] and result['temporarily_unavailable']
    async with app.state.sessions() as session, session.begin():
        state = await session.get(OwnerState, 1)
        cached = {**state.data['membership'], 'checked_at': (utcnow()-timedelta(minutes=16)).timestamp()}
        state.data = {**state.data, 'membership': cached}
    assert not (await check(True))['allowed']


async def test_gate_blocks_owner_resources_but_allows_session_and_recheck(client, app, monkeypatch):
    from unittest.mock import AsyncMock

    from test_finance_and_api import login
    await login(client)
    denied = {'allowed': False, 'title': 'News', 'url': 'https://t.me/news', 'temporarily_unavailable': False}
    check = AsyncMock(return_value=denied)
    monkeypatch.setattr(required_channel, 'check_membership', check)
    for path in ('/programs', '/bots', '/dashboard', '/sales', '/payouts', '/faq'):
        response = await client.get('/api/v1'+path)
        assert response.status_code == 403
        assert response.json()['detail']['code'] == 'required_channel'
    assert (await client.get('/api/v1/session')).status_code == 200
    assert (await client.get('/api/v1/required-channel')).json() == denied
    headers = {'Origin': 'https://partners.gramly.tech', 'X-CSRF-Token': client.cookies['gramly_partners_csrf']}
    response = await client.post('/api/v1/required-channel/check', headers=headers)
    assert response.status_code == 200 and check.call_args.kwargs['force']
    assert (await client.post('/api/v1/required-channel/check')).status_code == 403


async def test_paginated_program_keeps_one_anchor_and_connection_controls(app):
    from gramly_partners.models import Program
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    async with app.state.sessions() as session, session.begin():
        (await session.get(Program, 1)).description = '🐊<&' * 3000
    await dispatch(app, keys, callback='program:1', message_id=2)
    await drain(app, keys, telegram)
    token, anchor = await action(app, 'page:1')
    await dispatch(app, keys, callback=token, message_id=anchor)
    await drain(app, keys, telegram)
    async with app.state.sessions() as session:
        ui = ui_data(await session.get(OwnerState, 1))
        assert ui['page'] == 1 and ui['message_id'] == anchor
        assert 'connect:1' in ui['actions'].values() and 'page:0' in ui['actions'].values()
    assert sum(method == 'sendMessage' for method, _ in telegram.calls) == 1


async def test_async_notice_preserves_newer_token_form_and_html(app):
    from gramly_partners.bot import enqueue
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys, callback='program:1', message_id=2)
    await drain(app, keys, telegram)
    token, anchor = await action(app, 'connect:1')
    await dispatch(app, keys, callback=token, message_id=anchor)
    await drain(app, keys, telegram)
    async with app.state.sessions() as session, session.begin():
        enqueue(session, keys, 101, '<b>Другой бот подключён</b>', main_buttons(app.state.settings))
    await drain(app, keys, telegram)
    async with app.state.sessions() as session:
        state = await session.get(OwnerState, 1)
        ui = ui_data(state)
        assert state.step == 'token' and state.program_id == 1
        assert list(ui['actions'].values()) == ['menu']
        assert ui['route'] == 'connect:1'
    rendered = [payload for method, payload in telegram.calls if method == 'editMessageText'][-1]
    assert 'Другой бот подключён' in rendered['text'] and rendered['parse_mode'] == 'HTML'


async def test_gate_blocks_token_onboarding_and_keeps_committed_form(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys, callback='program:1', message_id=2)
    await drain(app, keys, telegram)
    token, anchor = await action(app, 'connect:1')
    await dispatch(app, keys, callback=token, message_id=anchor)
    await drain(app, keys, telegram)
    token_value = '777777:' + 'a' * 35
    await dispatch(app, keys, value=token_value, message_id=3, membership={'allowed': False})
    await drain(app, keys, telegram)
    async with app.state.sessions() as session:
        state = await session.get(OwnerState, 1)
        assert state.step == 'token' and state.program_id == 1
        assert 'required-channel:check' in ui_data(state)['actions'].values()
    assert not any(method in {'getMe', 'setWebhook'} for method, _ in telegram.calls)


async def test_missing_initial_message_identity_is_unknown_not_a_success(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    await dispatch(app, keys)
    class MissingIdentity(ScreenTelegram):
        async def call(self, token, method, payload=None, **kwargs):
            return True
    while item := await claim(app.state.sessions, Outbox, 60, lane='reply'):
        try:
            await process_outbox(app.state.sessions, app.state.settings, MissingIdentity(app.state.sessions), keys, *item)
        except TelegramError as error:
            assert error.ambiguous and error.code == 'owner_message_id_missing'
            await retry(app.state.sessions, Outbox, *item, error, app.state.settings, keys)
    async with app.state.sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == 'sendMessage'))
        assert row.status == 'unknown'


async def test_onboarding_probe_uses_no_db_connection_and_preserves_newer_fsm(app):
    from gramly_partners.models import InboxEvent, ManagedBot
    from gramly_partners.worker import process_inbox
    settings, sessions = app.state.settings, app.state.sessions
    settings.hello_registry_url, settings.hello_registry_secret = 'https://registry.test', 'r' * 32
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, step='newer-form', revision=99, data={}))
        session.add(InboxEvent(source_key='operation:onboard:1', update_id=1, actor_telegram_id=101,
                    payload_ciphertext=keys.encrypt(json.dumps({'kind': 'connect_token', 'owner_id': 1,
                    'program_id': 1, 'token': '777777:' + 'a' * 35, 'request_id': 'probe-request'}))))
    def registry(_request):
        assert sessions.kw['bind'].pool.checkedout() == 0
        return httpx.Response(200, json={'registered': False})
    async with httpx.AsyncClient(transport=httpx.MockTransport(registry)) as client:
        class ProbeTelegram(ScreenTelegram):
            async def call(self, token, method, payload=None, **kwargs):
                assert sessions.kw['bind'].pool.checkedout() == 0
                if method == 'getMe':
                    return {'id': 777777, 'is_bot': True, 'first_name': 'Probe'}
                if method == 'getWebhookInfo':
                    return {'url': ''}
                raise AssertionError(method)
        telegram = ProbeTelegram(sessions)
        telegram.client = client
        item = await claim(sessions, InboxEvent, 60, lane='operation')
        await process_inbox(sessions, settings, telegram, keys, *item)
    async with sessions() as session:
        assert (await session.get(OwnerState, 1)).revision == 99
        assert (await session.scalar(select(ManagedBot))).status == 'connecting'
        operation = await session.scalar(select(InboxEvent).where(InboxEvent.source_key.like('operation:%'), InboxEvent.bot_id.is_not(None)))
        assert json.loads(keys.decrypt(operation.payload_ciphertext))['request_id'] == 'probe-request'


async def test_explicit_start_replaces_old_anchor_only_after_new_message_is_confirmed(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys)
    await drain(app, keys, telegram)
    first = (await action(app, 'programs'))[1]
    await dispatch(app, keys, message_id=8)
    async with app.state.sessions() as session:
        assert ui_data(await session.get(OwnerState, 1))['message_id'] == first
    await drain(app, keys, telegram)
    second = (await action(app, 'programs'))[1]
    assert second != first
    calls = [(method, payload.get('message_id')) for method, payload in telegram.calls]
    assert calls.index(('deleteMessage', first)) > max(i for i, (method, _) in enumerate(calls) if method == 'sendMessage')


async def test_legacy_menu_is_retired_only_after_confirmed_replacement(app):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    await dispatch(app, keys, callback='program:1', message_id=5)
    async with app.state.sessions() as session:
        assert not any(row.method == 'deleteMessage' for row in await session.scalars(select(Outbox)))
    await drain(app, keys, telegram)
    sent = next(i for i, (method, _) in enumerate(telegram.calls) if method == 'sendMessage')
    deleted = next(i for i, (method, payload) in enumerate(telegram.calls)
                   if method == 'deleteMessage' and payload['message_id'] == 5)
    assert deleted > sent


@pytest.mark.parametrize('value', ['', '   ', '\t\n'])
async def test_empty_input_returns_actionable_menu(app, value):
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    await dispatch(app, keys, value=value)
    async with app.state.sessions() as session:
        ui = ui_data(await session.get(OwnerState, 1))
        assert 'programs' in ui['actions'].values()


@pytest.mark.parametrize(('older', 'newer'), [('member', 'left'), ('left', 'member'), ('error', 'left')])
async def test_newer_forced_membership_observation_governs_slow_check_result(app, older, newer):
    import asyncio
    settings, sessions = app.state.settings, app.state.sessions
    settings.required_channel_id = -100987654
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, step='menu', revision=1, data={'membership': {
            'channel_id': settings.required_channel_id, 'status': 'member', 'is_member': True,
            'checked_at': (utcnow()-timedelta(seconds=5)).timestamp()}}))
    started, release = asyncio.Event(), asyncio.Event()
    class RacingTelegram:
        calls = 0
        async def call(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                started.set()
                await release.wait()
                if older == 'error':
                    raise TelegramError('telegram_unavailable', retry_after=5)
                return {'status': older}
            return {'status': newer}
    telegram = RacingTelegram()
    slow = asyncio.create_task(required_channel.check_membership(sessions, settings, telegram, 101, force=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        fast = await required_channel.check_membership(sessions, settings, telegram, 101, force=True)
        assert fast['allowed'] is (newer == 'member')
        release.set()
        result = await asyncio.wait_for(slow, 2)
        assert result['allowed'] is (newer == 'member')
        assert result['temporarily_unavailable'] is (older == 'error')
        async with sessions() as session:
            assert (await session.get(OwnerState, 1)).data['membership']['status'] == newer
    finally:
        release.set()
        await asyncio.gather(slow, return_exceptions=True)


async def test_getme_timeout_keeps_encrypted_onboarding_pending_and_does_not_mutate_fsm(app):
    from gramly_partners.models import InboxEvent, ManagedBot
    from gramly_partners.worker import process_inbox
    settings, sessions = app.state.settings, app.state.sessions
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    token = '777777:' + 'a' * 35
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, step='newer-form', revision=99, data={}))
        session.add(InboxEvent(source_key='operation:onboard:1', update_id=1, actor_telegram_id=101,
                    payload_ciphertext=keys.encrypt(json.dumps({'kind': 'connect_token', 'owner_id': 1,
                    'program_id': 1, 'token': token}))))
    async def timeout(request):
        assert request.url.path.endswith('/getMe')
        assert sessions.kw['bind'].pool.checkedout() == 0
        raise httpx.ReadTimeout('mock getMe timeout', request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        item = await claim(sessions, InboxEvent, 60, lane='operation')
        with pytest.raises(TelegramError) as error:
            await process_inbox(sessions, settings, Telegram(client), keys, *item)
    assert error.value.retry_after == 5 and not error.value.ambiguous
    await retry(sessions, InboxEvent, *item, error.value, settings, keys)
    async with sessions() as session:
        row = await session.get(InboxEvent, item[0])
        assert row.status == 'pending' and token in keys.decrypt(row.payload_ciphertext)
        assert token not in row.payload_ciphertext and (await session.get(OwnerState, 1)).revision == 99
        assert await session.scalar(select(ManagedBot)) is None


async def test_old_connection_completion_preserves_newer_connecting_request_and_matching_result_finishes_it(app):
    from gramly_partners.bot import enqueue
    from gramly_partners.models import InboxEvent
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    telegram = ScreenTelegram(app.state.sessions)
    request_ids = []
    for suffix, message_id in [('a', 10), ('b', 11)]:
        await dispatch(app, keys, callback='program:1', message_id=2)
        await drain(app, keys, telegram)
        token, anchor = await action(app, 'connect:1')
        await dispatch(app, keys, callback=token, message_id=anchor)
        await drain(app, keys, telegram)
        await dispatch(app, keys, value='777777:'+suffix*35, message_id=message_id)
        await drain(app, keys, telegram)
        async with app.state.sessions() as session:
            ui = ui_data(await session.get(OwnerState, 1))
            request_ids.append(ui['request_id'])
            assert ui['route'] == 'connecting'
            operation = await session.scalar(select(InboxEvent).where(
                InboxEvent.source_key == 'operation:onboard:1', InboxEvent.update_id == message_id))
            assert json.loads(keys.decrypt(operation.payload_ciphertext))['request_id'] == request_ids[-1]
    request_id = request_ids[1]
    assert request_ids[0] != request_id
    for origin, body in [(request_ids[0], 'Бот A подключён'), (request_id, 'Бот B подключён')]:
        async with app.state.sessions() as session, session.begin():
            session.info['owner_ui_request_id'] = origin
            enqueue(session, keys, 101, body, main_buttons(app.state.settings))
        await drain(app, keys, telegram)
        async with app.state.sessions() as session:
            ui = ui_data(await session.get(OwnerState, 1))
        if origin != request_id:
            assert ui['route'] == 'connecting' and ui['request_id'] == request_id
            assert list(ui['actions'].values()) == ['menu']
            assert 'Токен получен' in ui['pages'][0]
        else:
            assert ui['route'] == 'menu' and ui['pages'] == [body]
            assert 'programs' in ui['actions'].values()
    assert all('_request_id' not in payload for _, payload in telegram.calls)


async def test_configure_completion_uses_original_token_admission_after_commit_and_ignores_stale_lease(app, monkeypatch):
    from gramly_partners import worker
    from gramly_partners.models import InboxEvent
    settings, sessions = app.state.settings, app.state.sessions
    settings.hello_registry_url, settings.hello_registry_secret = 'https://registry.test', 'r' * 32
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    accepted_at = utcnow()-timedelta(seconds=30)
    update = {'update_id': 1, 'message': {'message_id': 1, 'from': {'id': 101},
              'chat': {'id': 101, 'type': 'private'}, 'text': '777777:'+'a'*35}}
    async with sessions() as session, session.begin():
        session.add(OwnerState(owner_id=1, step='token', program_id=1, revision=1, data={}))
        session.add(InboxEvent(source_key='owner', update_id=1, actor_telegram_id=101,
                              created_at=accepted_at, payload_ciphertext=keys.encrypt(json.dumps(update))))
    observations = []
    def completed(operation, seconds, status='success'):
        assert sessions.kw['bind'].pool.checkedout() == 0
        observations.append((operation, seconds, status, utcnow()))
    monkeypatch.setattr(worker, 'observe_operation', completed)
    def registry(_request):
        return httpx.Response(200, json={'registered': False})
    async with httpx.AsyncClient(transport=httpx.MockTransport(registry)) as client:
        class ProbeTelegram:
            url = ''
            async def call(self, token, method, payload=None):
                assert sessions.kw['bind'].pool.checkedout() == 0
                if method == 'getMe':
                    return {'id': 777777, 'is_bot': True, 'first_name': 'Probe'}
                if method == 'getWebhookInfo':
                    return {'url': self.url}
                if method == 'setWebhook':
                    self.url = payload['url']
                return True
        telegram = ProbeTelegram()
        telegram.client = client
        for lane in ('owner', 'operation'):
            item = await claim(sessions, InboxEvent, 60, lane=lane)
            await worker.process_inbox(sessions, settings, telegram, keys, *item)
        async with sessions() as session:
            queued = await session.scalar(select(InboxEvent).where(InboxEvent.bot_id.is_not(None)))
            assert json.loads(keys.decrypt(queued.payload_ciphertext))['started_at'] == accepted_at.isoformat()
        configured = await claim(sessions, InboxEvent, 60, lane='operation')
        await worker.process_inbox(sessions, settings, telegram, keys, *configured)
        await worker.process_inbox(sessions, settings, telegram, keys, *configured)
    completions = [value for value in observations if value[0] == 'configure']
    assert len(completions) == 1 and completions[0][2] == 'success'
    _, seconds, _, observed_at = completions[0]
    assert seconds == pytest.approx((observed_at-accepted_at).total_seconds(), abs=1)
    async with sessions() as session:
        assert (await session.get(InboxEvent, configured[0])).status == 'done'
