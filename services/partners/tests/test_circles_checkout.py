import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from test_cash_gateways import intent, setup
from test_circles import tap
from test_circles_stars import Telegram, setup_stars

from gramly_partners import circles_bot, circles_payments
from gramly_partners.circles_checkout import cancel
from gramly_partners.circles_gateways import tick
from gramly_partners.circles_models import Customer, Order
from gramly_partners.circles_ui import EMOJI, invoice_message
from gramly_partners.gateway_models import GatewayCheckout
from gramly_partners.models import Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def test_replacement_closes_review_without_losing_late_payment_or_idempotency(app):
    sessions, settings, keys, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keys, user_id, pack_id, request_key='first')
    async with sessions() as session, session.begin():
        old = await session.scalar(select(Order))
        checkout = await session.scalar(select(GatewayCheckout))
        old_id, checkout_id = old.id, checkout.id
        old.status, old.invoice_message_ids = 'review', [123]
        checkout.status, checkout.provider, checkout.external_id = 'review', 'bigpay', 'old-invoice'
        checkout.charged_amount = 5000
    await intent(sessions, settings, keys, user_id, pack_id, request_key='second')
    # Retrying the same request, or an obsolete request, never cancels the replacement.
    await intent(sessions, settings, keys, user_id, pack_id, request_key='second')
    await intent(sessions, settings, keys, user_id, pack_id, request_key='first')
    async with sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(Order)) == 2
        old = await session.get(Order, old_id)
        assert old.cancelled_at and old.status == 'review'
        new = await session.scalar(select(Order).where(Order.id != old_id))
        assert new.cancelled_at is None
        current = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.id != checkout_id))
        current.due_at = utcnow() + timedelta(days=1)
        checkout = await session.get(GatewayCheckout, checkout_id)
        checkout.status, checkout.due_at = 'pending', utcnow()
    def provider(request):
        assert request.url.path.endswith('/check_status')
        return httpx.Response(200, json={'external_id': 'old-invoice', 'status': 'COMPLETED',
                                        'amount': '50', 'currency': 'RUB'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        assert await tick(sessions, settings, keys, client)
        assert await tick(sessions, settings, keys, client)
        assert not await tick(sessions, settings, keys, client)
    async with sessions() as session:
        assert (await session.get(Customer, user_id)).views == 10
        assert (await session.get(Order, old_id)).status == 'paid'
        assert (await session.get(GatewayCheckout, checkout_id)).applied_at
        messages = [json.loads(keys.decrypt(r.payload_ciphertext)) for r in await session.scalars(select(Outbox))]
        assert sum('_circles_paid' in row for row in messages) == 1
        assert any(row.get('message_id') == 123 and row.get('reply_markup') == {'inline_keyboard': []} for row in messages)


async def test_cancel_callback_from_financial_message_is_durable_and_owner_scoped(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f'buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}')
    assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        ident = order.id
        user = await session.get(Customer, order.customer_id)
        user.screen = {'message_id': 500, 'version': 'current'}
        order.invoice_message_ids = [100]
    await tap(sessions, settings, keys, 302, f'cancelinvoice:{ident}')
    async with sessions() as session:
        assert (await session.get(Order, ident)).cancelled_at is None
    await tap(sessions, settings, keys, 301, f'cancelinvoice:{ident}')
    await tap(sessions, settings, keys, 301, f'cancelinvoice:{ident}')
    async with sessions() as session:
        order = await session.get(Order, ident)
        assert order.cancelled_at and order.status == 'pending'
        assert (await session.scalar(select(Customer).where(Customer.telegram_id == 301))).views == 0
    buttons = invoice_message(ident, 'https://t.me/$fake', 'Test')['reply_markup']['inline_keyboard']
    assert buttons[0][0]['url'] == 'https://t.me/$fake'
    assert buttons[1][0]['callback_data'] == f'circles:cancelinvoice:{ident}'
    assert buttons[1][0]['icon_custom_emoji_id'] == EMOJI['close'][0]
    assert len(buttons[1][0]['callback_data'].encode()) <= 64


async def test_cancelled_stars_rejects_new_checkout_but_honors_already_approved_payment(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f'buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}')
    assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        ident = order.id
        order.checkout_query_id = 'already-approved'
        user = await session.get(Customer, order.customer_id)
        assert await cancel(session, keys, user, ident) == 'closed'
    query = {'pre_checkout_query': {'id': 'new-query', 'invoice_payload': circles_payments.STARS_PREFIX + ident,
              'from': {'id': 301}, 'currency': 'XTR', 'total_amount': 35}}
    payment = {'message': {'from': {'id': 301}, 'date': int(utcnow().timestamp()), 'successful_payment': {
        'invoice_payload': circles_payments.STARS_PREFIX + ident, 'currency': 'XTR', 'total_amount': 35,
        'telegram_payment_charge_id': 'late-verified-stars'}}}
    async with sessions() as session, session.begin():
        await circles_payments.process_stars_update(session, settings, keys, query, bot_id=None, ingress_is_test=True)
        await circles_payments.process_stars_update(session, settings, keys, payment, bot_id=None, ingress_is_test=True)
        await circles_payments.process_stars_update(session, settings, keys, payment, bot_id=None, ingress_is_test=True)
    async with sessions() as session:
        answers = [json.loads(keys.decrypt(r.payload_ciphertext)) for r in await session.scalars(select(Outbox).where(Outbox.method == 'answerPreCheckoutQuery'))]
        assert answers[-1]['ok'] is False
        assert (await session.scalar(select(Customer))).views == 10
        assert (await session.get(Order, ident)).status == 'paid'


async def test_paid_evidence_cannot_be_cancelled_and_queued_cancel_never_calls_provider(app):
    sessions, settings, keys, user_id, pack = await setup(app)
    await intent(sessions, settings, keys, user_id, pack)
    async with sessions() as session, session.begin():
        user = await session.get(Customer, user_id)
        order = await session.scalar(select(Order))
        ident = order.id
        checkout = await session.scalar(select(GatewayCheckout))
        checkout.status, checkout.paid_at = 'paid', utcnow()
        assert await cancel(session, keys, user, ident) == 'paid'
        assert order.cancelled_at is None
        checkout.status, checkout.paid_at = 'queued', None
        assert await cancel(session, keys, user, ident) == 'closed'
        assert order.status == 'cancelled' and checkout.status == 'failed'
    def forbidden(_):
        pytest.fail('cancelled queued invoice must not be created remotely')
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        assert not await tick(sessions, settings, keys, client)


async def test_cancelled_crypto_invoice_is_deleted_only_after_verified_unpaid_status(app):
    sessions, settings, keys, user_id, pack = await setup(app)
    async with sessions() as session, session.begin():
        order = Order(customer_id=user_id, pack_id=pack, kind='views', units=10,
            provider='crypto_pay', price_cents=500, is_test=True, status='pending',
            provider_invoice_id='42', expires_at=utcnow()+timedelta(minutes=5))
        session.add(order)
        await session.flush()
        ident=order.id
        user=await session.get(Customer,user_id)
        assert await cancel(session,keys,user,ident)=='closed'
    calls=[]
    class Crypto:
        async def invoices(self, **kwargs):
            return [{'invoice_id':42,'payload':circles_payments.PREFIX+ident,'currency_type':'fiat',
                     'fiat':'USD','amount':'5.00','status':'active'}]
        async def call(self,method,payload):
            calls.append((method,payload))
            return True
    assert await circles_payments.step(sessions,settings,Crypto(),keys)
    assert calls==[('deleteInvoice',{'invoice_id':42})]
    async with sessions() as session:
        assert (await session.get(Order,ident)).status=='cancelled'
        assert (await session.get(Customer,user_id)).views==0


async def test_cancellation_racing_invoice_send_removes_just_delivered_pay_button(app, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import update

    from gramly_partners import worker
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f'buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}')
    assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    async with sessions() as session, session.begin():
        for row in await session.scalars(select(Outbox)):
            if '_circles_invoice' not in json.loads(keys.decrypt(row.payload_ciphertext)):
                row.status = 'cancelled'
    calls=[]
    clock=utcnow()+timedelta(minutes=1)
    monkeypatch.setattr(worker,'utcnow',lambda:clock)
    async def call(token,method,payload):
        calls.append((method,payload))
        if method=='sendMessage':
            async with sessions() as session, session.begin():
                order=await session.scalar(select(Order))
                user=await session.get(Customer,order.customer_id)
                assert await cancel(session,keys,user,order.id)=='closed'
        return {'message_id':777}
    for _ in range(8):
        clock+=timedelta(seconds=2)
        async with sessions() as session, session.begin():
            await session.execute(update(Outbox).where(Outbox.status=='pending').values(due_at=clock))
        item=await worker.claim(sessions,Outbox,90,lane='reply')
        if not item:
            break
        await worker.process_outbox(sessions,settings,SimpleNamespace(call=call),keys,*item)
    assert [m for m,_ in calls]==['sendMessage','editMessageReplyMarkup']
    assert calls[-1][1]['message_id']==777
    assert calls[-1][1]['reply_markup']=={'inline_keyboard':[]}


async def test_cispay_preference_does_not_fall_back_to_bigpay_sbp_on_rejection(app):
    sessions,settings,keys,user,pack=await setup(app)
    settings.gateway_cispay_preferred=True
    settings.gateway_cispay_shop_id='test-shop'
    settings.gateway_cispay_api_key='fake-cis'
    await intent(sessions,settings,keys,user,pack)
    calls=[]
    def rejected(request):
        calls.append(str(request.url))
        assert request.url.host=='api.cispay.app'
        return httpx.Response(403,json={'error':'synthetic refusal'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(rejected)) as client:
        assert await tick(sessions,settings,keys,client)
        assert not await tick(sessions,settings,keys,client)
    assert len(calls)==1
    async with sessions() as session:
        assert (await session.scalar(select(GatewayCheckout))).status=='failed'


async def test_cispay_preference_keeps_reconciliation_of_old_bigpay_payments(app):
    sessions,settings,keys,user,pack=await setup(app)
    await intent(sessions,settings,keys,user,pack)
    settings.gateway_cispay_preferred=True
    settings.gateway_cispay_shop_id='test-shop'
    settings.gateway_cispay_api_key='fake-cis'
    async with sessions() as session,session.begin():
        checkout=await session.scalar(select(GatewayCheckout))
        checkout.provider,checkout.status,checkout.external_id='bigpay','pending','existing'
        checkout.charged_amount=checkout.amount
    def old_provider(request):
        assert request.url.host=='bigpay24.com' and request.url.path.endswith('/check_status')
        return httpx.Response(200,json={'external_id':'existing','status':'COMPLETED','amount':'50','currency':'RUB'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(old_provider)) as client:
        assert await tick(sessions,settings,keys,client)
        assert await tick(sessions,settings,keys,client)
    async with sessions() as session:
        assert (await session.get(Customer,user)).views==10
        assert (await session.scalar(select(Order))).status=='paid'


async def test_direct_same_request_is_idempotent_but_new_screen_replaces_invoice(app):
    sessions,settings,keys,clip,_,_=await setup_stars(app)
    await tap(sessions,settings,keys,301)
    async with sessions() as session,session.begin():
        user=await session.scalar(select(Customer))
        session.info['circles_screen']={'customer':user,'settings':settings,'force_send':True}
        quote=await circles_bot.sale_offer(session,'clip',clip,stars=True)
        ticket='s'+circles_bot.offer_revision(*quote,stars=True)
        await circles_bot.buy_direct(session,settings,keys,user,'clip',clip,ticket,request_key='screen-one')
        await circles_bot.buy_direct(session,settings,keys,user,'clip',clip,ticket,request_key='screen-one')
        assert await session.scalar(select(func.count()).select_from(Order))==1
        await circles_bot.buy_direct(session,settings,keys,user,'clip',clip,ticket,request_key='screen-two')
    async with sessions() as session:
        orders=list(await session.scalars(select(Order)))
        assert len(orders)==2
        assert sum(row.cancelled_at is None for row in orders)==1
        assert all(row.stars_amount==20 and row.purchase['clips'][0]['id']==clip for row in orders)
