import asyncio
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from test_team import admin_headers

from gramly_partners import bot, webhooks, worker
from gramly_partners.config import Settings
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import CatalogItem, InboxEvent, ManagedBot, Media, Outbox, StartEvent
from gramly_partners.team_models import TeamMember
from gramly_partners.telegram import Telegram

pytestmark = pytest.mark.asyncio


async def test_financial_lane_bypasses_owner_allowlist_pause_fifo_and_chat_lock(app):
    settings=app.state.settings.model_copy(update={"interface_webhook_secret":"s"*32})
    app.state.settings=settings
    app.include_router(webhooks.router)
    keyring=TokenKeyring.parse(settings.token_encryption_keys)
    async with app.state.sessions() as session,session.begin():
        session.add(Outbox(chat_id=303,method="sendMessage",payload_ciphertext=keyring.encrypt('{"text":"old"}')))
    update={"update_id":10,"pre_checkout_query":{"id":"query10","from":{"id":303},
                                               "currency":"XTR","total_amount":1,"invoice_payload":"missing-order"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://partners.test") as client:
        response=await client.post("/webhooks/owner",json=update,headers={"X-Telegram-Bot-Api-Secret-Token":"s"*32})
    assert response.status_code==200
    item=await worker.claim(app.state.sessions,InboxEvent,60,lane="payment",background_paused=True)
    assert item
    calls=[]
    class Recorder:
        async def call(self,token,method,payload):
            calls.append((token,method,payload))
            return True
    await worker.process_inbox(app.state.sessions,settings,Recorder(),keyring,*item)
    delivery=await worker.claim(app.state.sessions,Outbox,60,lane="payment")
    assert delivery
    async with app.state.sessions() as holder,holder.begin():
        await holder.execute(text("SELECT pg_advisory_xact_lock(:key)"),{"key":worker.lock_key("partners:send:None:303")})
        await asyncio.wait_for(worker.process_outbox(app.state.sessions,settings,Recorder(),keyring,*delivery),1)
    assert calls[0][0]==settings.interface_bot_token
    assert calls[0][1]=="answerPreCheckoutQuery" and calls[0][2]["ok"] is False


async def test_payment_update_ids_are_namespaced_by_merchant(app):
    app.state.settings=app.state.settings.model_copy(update={"interface_webhook_secret":"s"*32})
    app.include_router(webhooks.router)
    async with app.state.sessions() as session,session.begin():
        session.add(ManagedBot(id=1,owner_id=1,telegram_id=777,program_id=1,status="active",webhook_secret="c"*32))
    event={"update_id":1,"pre_checkout_query":{"id":"q","from":{"id":303}}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://partners.test") as client:
        for path,secret in [("/webhooks/clients/1","c"*32),("/webhooks/owner","s"*32)]:
            assert (await client.post(path,json=event,headers={"X-Telegram-Bot-Api-Secret-Token":secret})).status_code==200
    async with app.state.sessions() as session:
        assert set(await session.scalars(select(InboxEvent.source_key)))=={"payment:stars:live:owner","payment:stars:live:1"}


async def test_ingress_realm_is_telegram_transport_even_if_checkout_disabled(app):
    app.state.settings = app.state.settings.model_copy(update={
        "interface_webhook_secret": "s" * 32, "payment_environment": "live",
        "telegram_test_environment": True, "stars_enabled": False,
    })
    app.include_router(webhooks.router)
    event = {"update_id": 5, "message": {"from": {"id": 303}, "successful_payment": {
        "currency": "XTR", "total_amount": 1, "invoice_payload": "unmatched-live-payload",
        "telegram_payment_charge_id": "test-transport-charge",
    }}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://partners.test") as client:
        assert (await client.post("/webhooks/owner", json=event,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s" * 32})).status_code == 200
    async with app.state.sessions() as session:
        assert (await session.scalar(select(InboxEvent))).source_key == "payment:stars:test:owner"


async def test_paused_client_is_silent_and_does_not_record_start(app):
    keyring=TokenKeyring.parse(app.state.settings.token_encryption_keys)
    async with app.state.sessions() as session,session.begin():
        session.add(ManagedBot(id=1,owner_id=1,telegram_id=777,program_id=1,status="paused"))
    async with app.state.sessions() as session,session.begin():
        event=InboxEvent(bot_id=1,source_key="client:1",update_id=1,payload_ciphertext=keyring.encrypt("{}"))
        await bot.client_event(session,app.state.settings,keyring,event,{"message":{"text":"/start", "from":{"id":303},
                                                                                    "chat":{"id":303,"type":"private"}}})
    async with app.state.sessions() as session:
        assert await session.scalar(select(func.count(Outbox.id)))==0
        assert await session.scalar(select(func.count(StartEvent.id)))==0


async def test_stars_test_transport_cannot_charge_live_endpoint():
    with pytest.raises(ValidationError):
        Settings(stars_enabled=True,payment_environment="test",telegram_test_environment=False)
    paths=[]
    async def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200,json={"ok":True,"result":"test-invoice"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        telegram=Telegram(client,test_environment=True)
        assert await telegram.call("fake-token","createInvoiceLink",{})=="test-invoice"
    assert paths==["/botfake-token/test/createInvoiceLink"]


async def test_catalog_permissions_noop_and_media_immutability(app,client):
    media_id=str(uuid4())
    async with app.state.sessions() as session,session.begin():
        session.add_all([TeamMember(telegram_id=303,sso_username="viewer",permissions=["content.view"]),
                         TeamMember(telegram_id=404,sso_username="publisher",permissions=["content.view","content.publish"])])
        session.add(Media(id=media_id,storage_key="fixture",size_bytes=10,uploaded_by="test"))
        await session.flush()
        session.add(CatalogItem(id=1,program_id=1,title="Bundle",media_id=media_id))
    viewer={**admin_headers(),"X-authentik-username":"viewer"}
    for fields in [{},{"state":None}]:
        response=await client.patch("/api/admin/v1/partners/catalog/1",headers=viewer,
                                     json={"revision":1,"reason":"No-op mutation",**fields})
        assert response.status_code==422
    publisher={**admin_headers(),"X-authentik-username":"publisher"}
    response=await client.patch("/api/admin/v1/partners/catalog/1",headers=publisher,
                                 json={"revision":1,"state":"published","reason":"Reviewed"})
    assert response.status_code==200,response.text
    assert response.json()["revision"]==2
    assert (await client.patch("/api/admin/v1/partners/catalog/1",headers={**publisher,"Idempotency-Key":"new-key-edit-0001"},
                              json={"revision":2,"title":"Updated through SSO","reason":"Shared SSO access"})).status_code==200
    assert (await client.patch("/api/admin/v1/partners/catalog/1",headers=admin_headers(),
                              json={"revision":2,"media_ids":[media_id],"reason":"No replacement"})).status_code==422
