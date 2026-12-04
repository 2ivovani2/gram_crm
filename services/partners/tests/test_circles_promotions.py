import asyncio
import json
import os
import statistics
from datetime import timedelta
from time import perf_counter

import pytest
from sqlalchemy import func, select, update
from test_circles import catalog, context, tap
from test_team import admin_headers

from gramly_partners import circles_bot, circles_campaigns, circles_payments, circles_promotions
from gramly_partners.circles_campaign_models import (
    CampaignAttempt,
    CampaignPolicy,
    CampaignRecipient,
    CampaignTemplate,
)
from gramly_partners.circles_models import Author, AuthorAccess, Clip, ClipAccess, Customer, Order
from gramly_partners.circles_promotion_models import Promotion, PromotionChange, PromotionGift
from gramly_partners.models import Outbox, utcnow

pytestmark = pytest.mark.asyncio
PREFIX = "/api/admin/v1/partners/circles/promotions"


async def setup(app, *, count=3):
    sessions, settings, keys = context(app)
    settings.payment_environment = settings.default_ledger_mode = "live"
    settings.crypto_pay_api_base_url = "https://pay.crypt.bot"
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    settings.circles_campaigns_enabled = settings.circles_promotions_enabled = True
    clip, author, *_ = await catalog(sessions)
    async with sessions() as session, session.begin():
        original = await session.get(Author, author)
        original.resale_allowed, original.telegram_username = True, "test_author"
        original.price_cents, original.rub_price_cents = 604, 50000
        from gramly_partners.models import Media
        for i in range(count-1):
            a = Author(name=f"Gift {i}", gender="male" if i % 2 == 0 else "alt", teaser="Public", profile="Secret",
                published=True, resale_allowed=True, telegram_username="gift_author", price_cents=900, rub_price_cents=74500)
            session.add(a)
            await session.flush()
            m = Media(id=f"gift-media-{i}", storage_key=f"gift-{i}", size_bytes=12, content_type="video/mp4", uploaded_by="test")
            session.add(m)
            await session.flush()
            session.add(Clip(author_id=a.id, media_id=m.id, title="Gift clip", published_at=utcnow()))
        templates=[CampaignTemplate(kind="promotion",message=message,enabled=True) for message in circles_promotions.TEMPLATES]
        session.add_all(templates)
        await session.flush()
        session.add(Promotion(interface_bot_id=settings.interface_bot_id,is_test=False,enabled=True,notices_enabled=True,
            version=1,title=circles_promotions.TITLE,message=circles_promotions.MESSAGE,template_ids=[t.id for t in templates]))
        session.add(CampaignPolicy(id=1,enabled=True,new_tasks=True,new_clips=True,recurring=True))
    await tap(sessions,settings,keys,301,at=utcnow()-timedelta(hours=1))
    return sessions,settings,keys,author,clip


async def paid_order(sessions,settings,keys,author):
    async with sessions() as session, session.begin():
        user=await session.scalar(select(Customer).where(Customer.telegram_id==301).with_for_update())
        amount,purchase=await circles_bot.sale_offer(session,"author",author,user=user)
        order=Order(customer_id=user.id,kind="author",target_id=author,purchase=purchase,units=len(purchase['clips']),
            provider="crypto_pay",price_cents=amount,is_test=False,status="pending",expires_at=utcnow()+timedelta(hours=1))
        session.add(order)
        await session.flush()
        await circles_promotions.created(session,order)
        await circles_payments.fulfill(session,keys,user,order,utcnow(),"invoice-"+order.id,settings=settings)
        return order.id,user.id


async def test_contract_no_price_change_and_gift_is_not_another_sale(app):
    sessions,settings,keys,author,clip=await setup(app)
    ident,buyer=await paid_order(sessions,settings,keys,author)
    async with sessions() as session:
        order=await session.get(Order,ident)
        assert order.price_cents==604 and order.purchase['promotion']['version']==1
    assert await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session:
        gift=await session.get(PromotionGift,ident)
        assert gift.status=='issued' and gift.author_id != author
        assert await session.get(ClipAccess,(buyer,gift.purchase['clips'][0]['id']))
        assert await session.get(AuthorAccess,(buyer,gift.author_id))
        assert await session.scalar(select(func.count()).select_from(Order))==1
        assert (await session.get(Customer,buyer)).views==0
        assert await circles_bot.paid_target(session,await session.get(Customer,buyer),'author',gift.author_id)
    assert not await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session,session.begin():
        (await session.get(Customer,buyer)).screen={'message_id':17,'version':'current','pending':{}}
    await tap(sessions,settings,keys,301,f'gift:{ident}')
    await tap(sessions,settings,keys,301,f'bought:g{ident}')


async def test_promised_gift_survives_disable_duplicates_and_two_replicas(app):
    sessions,settings,keys,author,_=await setup(app)
    ident,buyer=await paid_order(sessions,settings,keys,author)
    async with sessions() as session,session.begin():
        promotion=await session.scalar(select(Promotion))
        promotion.enabled=False
        assert await circles_promotions.promised(session,await session.get(Customer,buyer),await session.get(Order,ident),settings)
    settings.circles_promotions_enabled=False
    await asyncio.gather(*(circles_promotions.tick(sessions,settings,keys) for _ in range(2)))
    async with sessions() as session:
        assert (await session.get(PromotionGift,ident)).status=='issued'
        assert await session.scalar(select(func.count()).select_from(PromotionGift))==1
        assert await session.scalar(select(func.count()).select_from(PromotionChange).where(PromotionChange.key=='paid:'+ident))==1
        delivered=[json.loads(keys.decrypt(r.payload_ciphertext)) for r in await session.scalars(select(Outbox).where(Outbox.method=='sendMessage'))]
        assert sum('Ваш подарок готов' in r.get('text','') for r in delivered)==1


async def test_no_candidate_no_promise_and_exhaustion_preserves_obligation(app):
    sessions,settings,keys,author,clip=await setup(app,count=1)
    async with sessions() as session:
        user=await session.scalar(select(Customer))
        quote=await circles_bot.sale_offer(session,'author',author,user=user)
        assert 'promotion' not in quote[1]
    # A legitimate promise is preserved if another purchase consumes the pool before allocation.
    async with sessions() as session,session.begin():
        user=await session.scalar(select(Customer))
        quote=await circles_bot.sale_offer(session,'author',author)
        quote[1]['promotion']={'id':1,'version':1,'interface_bot_id':settings.interface_bot_id,'is_test':False,'rule':'author-random-gift-v1'}
        order=Order(customer_id=user.id,kind='author',target_id=author,purchase=quote[1],units=1,
            price_cents=604,provider='crypto_pay',is_test=False,status='pending',expires_at=utcnow()+timedelta(hours=1))
        session.add(order)
        await session.flush()
        await circles_payments.fulfill(session,keys,user,order,utcnow(),'one',settings=settings)
        ident=order.id
    assert await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session:
        assert (await session.get(PromotionGift,ident)).status=='waiting'
        assert (await session.get(Order,ident)).status=='paid'


async def test_old_orders_manual_access_and_refunds(app):
    sessions,settings,keys,author,_=await setup(app)
    ident,buyer=await paid_order(sessions,settings,keys,author)
    await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session,session.begin():
        await circles_promotions.refund(session,ident)
        await circles_promotions.refund(session,ident)
        gift=await session.get(PromotionGift,ident)
        assert gift.status=='review' and await session.get(ClipAccess,(buyer,gift.purchase['clips'][0]['id']))
        old=await session.get(Order,ident)
        old.purchase={k:v for k,v in old.purchase.items() if k!='promotion'}
        assert not await circles_promotions.promised(session,await session.get(Customer,buyer),old,settings)
        assert await session.scalar(select(func.count()).select_from(PromotionChange).where(PromotionChange.key=='refund:'+ident))==1


async def test_promotion_attempts_obey_actual_12_hours_and_purchase_suppression(app,monkeypatch):
    sessions,settings,keys,author,_=await setup(app)
    now=utcnow()
    monkeypatch.setattr(circles_campaigns,'utcnow',lambda:now)
    async with sessions() as session,session.begin():
        await session.execute(update(Outbox).values(status='cancelled'))
    assert await circles_campaigns.tick(sessions,settings,keys)
    async with sessions() as session,session.begin():
        recipient=await session.scalar(select(CampaignRecipient))
        assert recipient.target=='promotion'
        out=await session.get(Outbox,recipient.outbox_id)
        assert await circles_campaigns.reserve(session,settings,out,{'recipient_id':recipient.id})=='send'
        recipient_id=recipient.id
        await circles_campaigns.result(session,out,status='sent',message_id=22)
        out.status='sent'
        (await session.get(CampaignPolicy,1)).next_attempt_at=None
        # A retry cannot use the 12-hour calendar bucket to bypass the real attempt clock.
        assert await circles_campaigns.reserve(session,settings,out,{'recipient_id':recipient_id})=='defer'
    await paid_order(sessions,settings,keys,author)
    async with sessions() as session,session.begin():
        recipient=await session.get(CampaignRecipient,recipient_id)
        out=await session.get(Outbox,recipient.outbox_id)
        assert await circles_campaigns.reserve(session,settings,out,{'recipient_id':recipient.id})=='cancel'


async def test_promotion_rotates_all_four_templates_before_repeating(app):
    from gramly_partners.circles_promotion_campaign import tick
    sessions,settings,keys,_,_=await setup(app)
    now=utcnow()
    chosen=[]
    async with sessions() as session:
        expected=list((await session.scalar(select(Promotion))).template_ids)
    for _ in range(5):
        async with sessions() as session,session.begin():
            assert await tick(session,settings,keys,0,now)
            recipient=await session.scalar(select(CampaignRecipient).order_by(CampaignRecipient.id.desc()).limit(1))
            chosen.append(recipient.template_id)
            recipient.status,recipient.attempted_at='sent',now
            session.add(CampaignAttempt(recipient_id=recipient.id,customer_id=recipient.customer_id,at=now,is_recurring=True))
            (await session.get(Outbox,recipient.outbox_id)).status='sent'
        now+=timedelta(hours=13)
    assert chosen==expected+[expected[0]]
    async with sessions() as session:
        attempts=list(await session.scalars(circles_campaigns.recurring_attempts(recipient.customer_id,now-timedelta(hours=13))))
        assert len(attempts)==2


async def test_admin_contract_real_permission_routes_and_versions(app,client):
    from gramly_partners.auth import resource_permission
    from gramly_partners.circles_admin import router
    app.include_router(router)
    sessions,settings,keys,author,_=await setup(app)
    headers=admin_headers('promotion-config-0001')
    response=await client.get(PREFIX,headers=headers)
    assert response.status_code==200,response.text
    body=response.json()
    for key in ('id','runtime_enabled'):
        body.pop(key)
    body['message']='Хочешь подарок? 👀'
    response=await client.put(PREFIX,json=body,headers=headers)
    assert response.status_code==200,response.text
    assert response.json()['version']==2
    assert (await client.put(PREFIX,json=body,headers=admin_headers('promotion-stale-0001'))).status_code==409
    assert resource_permission('/circles/promotions','GET')=='content.view'
    assert resource_permission('/circles/promotions/report','GET')=='analytics.view'
    assert resource_permission('/circles/promotions/gifts','GET')=='analytics.view'
    assert resource_permission('/circles/promotions','PUT')=='content.edit'
    report=await client.get(PREFIX+'/report?days=7',headers=headers)
    assert report.status_code==200,report.text
    assert report.json()['totals'] is None
    assert (await client.get(PREFIX+'/report?days=8',headers=headers)).status_code==422


async def test_incremental_reports_idempotent_and_empty_run_freshness(app):
    from gramly_partners.maintenance import ReportSnapshot
    sessions,settings,keys,author,_=await setup(app)
    await paid_order(sessions,settings,keys,author)
    await circles_promotions.tick(sessions,settings,keys)
    now=utcnow()
    async with sessions() as session,session.begin():
        assert await circles_promotions.collect(session,now)==3
    later=now+timedelta(minutes=15)
    async with sessions() as session,session.begin():
        assert await circles_promotions.collect(session,later)==0
        report=await session.get(ReportSnapshot,'circles:promotion:1')
        assert report.collected_at==later
        totals=list(report.payload['daily'].values())[0]
        assert totals['paid']==totals['issued']==1 and totals['USD']==604
        assert report.payload['complete']


async def test_real_checkout_snapshot_old_button_refresh_and_gift_history(app):
    from gramly_partners.circles_screen import finish_screen
    sessions,settings,keys,author,_=await setup(app)
    async def acknowledge(needle):
        async with sessions() as session,session.begin():
            rows=list(await session.scalars(select(Outbox).where(Outbox.method=='sendMessage').order_by(Outbox.id.desc()).limit(5)))
            row=next(r for r in rows if needle in json.loads(keys.decrypt(r.payload_ciphertext)).get('text',''))
            payload=json.loads(keys.decrypt(row.payload_ciphertext))
            user=await session.scalar(select(Customer).where(Customer.telegram_id==301))
            await finish_screen(session,keys,user,row.id,payload['_circles_screen'],17,'text',False)
            row.status='sent'
            return payload['reply_markup']['inline_keyboard'][0][0]['callback_data'].removeprefix('circles:')
    await tap(sessions,settings,keys,301,f'method:author:crypto:{author}')
    button=await acknowledge('Случайная анкета в подарок')
    async with sessions() as session,session.begin():
        (await session.scalar(select(Promotion))).version+=1
    await tap(sessions,settings,keys,301,button)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order))==0
    button=await acknowledge('Предложение обновилось')
    await tap(sessions,settings,keys,301,button)
    async with sessions() as session:
        order=await session.scalar(select(Order))
        assert order and order.purchase['promotion']['version']==2 and order.price_cents==604


async def test_repeated_purchases_never_gift_an_owned_or_previous_author(app,monkeypatch):
    sessions,settings,keys,author,_=await setup(app,count=5)
    monkeypatch.setattr(circles_promotions.secrets,'choice',lambda ids:ids[0])
    first,buyer=await paid_order(sessions,settings,keys,author)
    await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session:
        gift1=await session.get(PromotionGift,first)
        previous=gift1.author_id
        user=await session.get(Customer,buyer)
        left=list(await session.scalars(circles_promotions.candidates(user)))
    second,_=await paid_order(sessions,settings,keys,left[0])
    await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session:
        gift2=await session.get(PromotionGift,second)
        assert gift2.author_id not in {author,previous,left[0]}
        assert await session.scalar(select(func.count()).select_from(Order))==2


async def test_live_test_gift_access_and_metadata_are_isolated(app):
    sessions,settings,keys,author,_=await setup(app)
    ident,buyer=await paid_order(sessions,settings,keys,author)
    await circles_promotions.tick(sessions,settings,keys)
    async with sessions() as session,session.begin():
        test_user=Customer(telegram_id=401,is_test=True,interface_bot_id=settings.interface_bot_id,views=0)
        session.add(test_user)
        await session.flush()
        assert 'promotion' not in (await circles_bot.sale_offer(session,'author',author,user=test_user))[1]
        order=await session.get(Order,ident)
        assert not await circles_promotions.promised(session,test_user,order,settings)
    await tap(sessions,settings,keys,302,f'gift:{ident}')
    async with sessions() as session:
        rows=list(await session.scalars(select(Outbox).where(Outbox.chat_id==302,Outbox.method=='sendMessage')))
        assert any('Подарок пока недоступен' in json.loads(keys.decrypt(r.payload_ciphertext)).get('text','') for r in rows)


async def test_external_premium_emoji_verified_before_config_transaction(app,client,monkeypatch):
    from gramly_partners.circles_admin import router
    from gramly_partners.telegram import Telegram
    app.include_router(router)
    sessions,settings,*_=await setup(app)
    async def verify(self,token,method,payload):
        assert sessions.kw['bind'].sync_engine.pool.checkedout()==0
        assert method=='getCustomEmojiStickers' and payload['custom_emoji_ids']==['99999999999999999']
        return [{'custom_emoji_id':'99999999999999999','emoji':'🍑'}]
    monkeypatch.setattr(Telegram,'call',verify)
    headers=admin_headers('promo-emoji-verify-0001')
    body=(await client.get(PREFIX,headers=headers)).json()
    for key in ('id','runtime_enabled'):
        body.pop(key)
    body['templates'][0]={'message':'👀 Подарок 🍑','rich_text':{'message':[{'type':'custom_emoji','offset':11,'length':2,'custom_emoji_id':'99999999999999999'}]}}
    response=await client.put(PREFIX,json=body,headers=headers)
    assert response.status_code==200,response.text
    assert response.json()['templates'][0]['rich_text']['message'][0]['custom_emoji_id']=='99999999999999999'


async def test_settled_referral_facts_are_reused_without_double_count(app):
    from gramly_partners.circles_analytics_collect import financial_fact
    from gramly_partners.circles_referral_models import ReferralEntry
    from gramly_partners.maintenance import ReportSnapshot
    sessions,settings,keys,author,_=await setup(app)
    order_id,buyer=await paid_order(sessions,settings,keys,author)
    async with sessions() as session,session.begin():
        entry=ReferralEntry(key='promotion-referral-fact',is_test=False,kind='commission',customer_id=buyer,order_id=order_id,
            pending_delta=0,balance_delta=0,reserved_delta=0,paid_delta=0,actor='',
            metrics={'commission_micro':800000,'gramly_micro':200000,'merchant_fee_micro':10000,'valuations':1,'fees_unknown':0})
        session.add(entry)
        await session.flush()
        await financial_fact(session,'referral',str(entry.id))
        await financial_fact(session,'referral',str(entry.id))
        await circles_promotions.collect(session,utcnow())
        report=await session.get(ReportSnapshot,'circles:promotion:1')
        totals=list(report.payload['daily'].values())[0]
        assert totals['commission_micro']==800000 and totals['gramly_micro']==200000
        assert totals['merchant_fee_micro']==10000 and totals['valuations']==1


async def test_batched_eligibility_is_private_to_each_customer(app):
    sessions, settings, keys, author, clip = await setup(app)
    now = utcnow()
    for actor in (302, 303, 304):
        await tap(sessions, settings, keys, actor, at=now-timedelta(hours=1))
    async with sessions() as session, session.begin():
        users = {u.telegram_id: u for u in await session.scalars(select(Customer))}
        authors = list(await session.scalars(select(Author.id).order_by(Author.id)))
        session.add(ClipAccess(customer_id=users[301].id, clip_id=clip, access_kind='permanent'))
        for actor, ident, target in ((303, 'existing-payment', author), (304, 'existing-gift-source', authors[1])):
            session.add(Order(id=ident, customer_id=users[actor].id, kind='author', target_id=target,
                units=1, provider='crypto_pay', price_cents=900, is_test=False, status='paid',
                purchase={'version': 1, 'author_id': target},
                expires_at=now+timedelta(hours=1)))
        await session.flush()
        session.add(PromotionGift(order_id='existing-gift-source', promotion_id=1,
            customer_id=users[304].id, interface_bot_id=settings.interface_bot_id, is_test=False,
            version=1, status='issued', author_id=author, purchase={'author_id': author}, due_at=now))
        await session.execute(update(Outbox).values(status='cancelled'))
    async with sessions() as session:
        eligible = dict((await session.execute(select(Customer.telegram_id,
            func.array(circles_promotions.candidates(Customer).correlate(Customer)
                .order_by(Author.id).limit(10).scalar_subquery())))).all())
        assert eligible == {301: authors[1:], 302: authors, 303: authors[1:], 304: [authors[2]]}
    assert await circles_campaigns.tick(sessions, settings, keys)
    async with sessions() as session:
        recipients = set(await session.scalars(select(Customer.telegram_id).join(CampaignRecipient,
            CampaignRecipient.customer_id == Customer.id)))
        assert recipients == {301, 302, 303}


@pytest.mark.skipif(os.environ.get('PARTNERS_PROMOTION_LOAD_CHECK')!='1',reason='Opt in on an idle isolated database')
async def test_promotion_p95_budget(app,tmp_path):
    sessions,settings,keys,author,clip=await setup(app)
    async with sessions() as session,session.begin():
        user=await session.scalar(select(Customer))
        session.add(ClipAccess(customer_id=user.id,clip_id=clip,access_kind='permanent'))
        session.add_all(Customer(telegram_id=100000+i,interface_bot_id=settings.interface_bot_id,is_test=False,
            last_activity_at=utcnow()-timedelta(hours=1),views=1,opted_in=True) for i in range(500))
        await session.execute(update(Outbox).values(status='cancelled'))
    timings={False:[],True:[]}
    for mode in (False,True,True,False):
        settings.circles_promotions_enabled=mode
        for _ in range(30):
            await tap(sessions,settings,keys,301,f'clip:{clip}')
        done=asyncio.Event()
        async def background(done=done):
            while not done.is_set():
                await circles_campaigns.tick(sessions,settings,keys)
                await circles_promotions.tick(sessions,settings,keys)
                try:
                    await asyncio.wait_for(done.wait(),5)
                except TimeoutError:
                    pass
        task=asyncio.create_task(background())
        began=perf_counter()
        try:
            for index in range(500):
                start=perf_counter()
                await tap(sessions,settings,keys,301,f'clip:{clip}')
                timings[mode].append((perf_counter()-start)*1000)
                await asyncio.sleep(max(0,began+(index+1)*6/500-perf_counter()))
        finally:
            done.set()
            await task
    result={str(k):{'samples':len(v),'p95_ms':statistics.quantiles(v,n=100)[94]} for k,v in timings.items()}
    result['p95_ratio']=result['True']['p95_ms']/result['False']['p95_ms']
    result['pool_overflow']=max(0,sessions.kw['bind'].pool.overflow())
    result['isolated_database']=True
    output=os.environ.get('PARTNERS_PROMOTION_LOAD_OUTPUT',str(tmp_path/'promotion-load.json'))
    from pathlib import Path
    Path(output).write_text(json.dumps(result,indent=2))
    assert result['p95_ratio']<=1.10,result
    assert result['pool_overflow']==0,result
