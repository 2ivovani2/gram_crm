"""Isolated staging release gate; no Telegram calls or customer data."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message
from gramly_welcome import flow_delivery
from gramly_welcome.advertising import AD_FLAG, ad_statistics
from gramly_welcome.broadcasts import BroadcastContext
from gramly_welcome.config import get_settings
from gramly_welcome.content_compiler import AttachmentSpec, compile_step
from gramly_welcome.models import (
    AdCreative,
    Base,
    Broadcast,
    BroadcastRecipient,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    FeatureFlag,
    ManagedBot,
    Owner,
    Plan,
)
from gramly_welcome.telegram_delivery import send_compiled_operation
from gramly_welcome.workers import delivery
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class Storage:
    @asynccontextmanager
    async def materialize(self, _media):
        yield Path('/synthetic/media.png')


class Telegram:
    id = 1
    fail_text = False

    def __init__(self):
        self.albums = []
        self.texts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def send_media_group(self, chat_id, media):
        self.albums.append(len(media))
        return [Message(message_id=i+1, date=datetime.now(UTC), chat=Chat(id=chat_id, type='private')) for i in range(len(media))]

    async def send_message(self, chat_id, text, **kwargs):
        self.texts.append(text)
        if self.fail_text:
            self.fail_text = False
            raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text='synthetic'), message='synthetic', retry_after=1)
        return Message(message_id=99, date=datetime.now(UTC), chat=Chat(id=chat_id, type='private'), text=text, entities=kwargs.get('entities'))


async def main():
    url = make_url(get_settings().database_url)
    assert url.database == 'gramly_welcome_staging', 'Staging database required'
    url = url.set(host='gramly-crm-postgres-rw.gramly-crm.svc.cluster.local', port=5432)
    schema = 'ad_album_smoke_' + uuid4().hex
    engine = create_async_engine(url, pool_size=1, max_overflow=0,
        connect_args={'server_settings': {'search_path': schema, 'statement_timeout': '2000', 'lock_timeout': '1000'}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    keyboard = {'kind':'inline','rows':[[{'text':'Open','action_type':'url','value':'https://gramly.tech'}]]}
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1, telegram_id=1), Plan(id=1, slug='free', display_name='Free', max_bots=10, max_channels=10,
                monthly_delivery_operations=10000, media_storage_bytes=100000, entitlements={}),
                FeatureFlag(key=AD_FLAG, enabled=True, config={'creative_id':1,'revision':0}),
                AdCreative(id=1, name='Synthetic', text='Synthetic', entities=[], spec={'payload':{'type':'text','text':'Main'},
                    'attachments':[{'media_type':'photo','storage_key':'catalog/uploads/'+str(i)*64+'.png','payload':{}} for i in range(3)],
                    'keyboard':keyboard,'delay_after_seconds':90})])
            await session.flush()
            session.add(ManagedBot(id=1, public_id=uuid4(), owner_id=1, telegram_id=10, display_name='Synthetic',
                token_ciphertext='synthetic', webhook_secret='synthetic', path_secret='synthetic'))
            await session.flush()
            session.add_all([Channel(connection_enabled=True, is_active=True, id=1,bot_id=1,telegram_id=-1,title='Synthetic'),
                Contact(id=1,bot_id=1,telegram_id=20,bot_started=True,personal_dialog_started_at=now),
                ContentFlow(id=1,bot_id=1,name='Synthetic',kind='welcome')])
            await session.flush()
            session.add(ContentFlowVersion(id=1,flow_id=1,version=1,status='published',author_telegram_id=1))
            await session.flush()
            session.add(ContentStep(id=1,version_id=1,position=0,payload={'type':'text','text':'Client'}))
        async with sessions() as session, session.begin():
            bot = await session.get(ManagedBot, 1)
            flow_id = await flow_delivery.schedule_content_flow(session, bot=bot,channel_id=1,contact_id=1,event_key='synthetic')
        async with sessions() as session:
            operations = await flow_delivery.claim_operation_batch(session,worker_id='synthetic',limit=10,lease_seconds=60)
            assert len(operations)==1
            await flow_delivery.finish_operation(session,operations[0].id,'synthetic',success=True)
        async with sessions() as session:
            operations = list(await session.scalars(select(DeliveryOperation).where(DeliveryOperation.flow_delivery_id==flow_id).order_by(DeliveryOperation.position)))
            assert operations[1].due_at == operations[0].sent_at + timedelta(seconds=90)
            assert [op.operation_type for op in operations[1:]] == ['media_group','text']
        async with sessions() as session:
            assert await flow_delivery.claim_operation_batch(session,worker_id='synthetic',limit=10,lease_seconds=60)==[]
        telegram = Telegram()
        for operation in operations[1:]:
            await send_compiled_operation(telegram,20,operation.operation_type,operation.payload,operation.media,Storage())
            async with sessions() as session, session.begin():
                stored = await session.get(DeliveryOperation,operation.id)
                stored.lease_owner='synthetic'
            async with sessions() as session:
                await flow_delivery.finish_operation(session,operation.id,'synthetic',success=True)
        assert telegram.albums==[3] and telegram.texts==['Main']
        async with sessions() as session:
            assert (await ad_statistics(session))[0]['stats']['sent']==1
        async with sessions() as session, session.begin():
            session.add(Broadcast(id=1,owner_id=1,bot_id=1,name='Synthetic',content={},status='running',idempotency_key='synthetic'))
            await session.flush()
            session.add(BroadcastRecipient(id=1,broadcast_id=1,contact_id=1,status='processing',attempts=1,lease_owner='synthetic',
                lease_expires_at=now+timedelta(minutes=5),due_at=now))
        broadcast_ops = compile_step({'type':'text','text':'Broadcast'},[AttachmentSpec('photo',f'synthetic/{i}') for i in range(5)],keyboard)
        async def context(session, recipient_id):
            return BroadcastContext(await session.get(BroadcastRecipient,recipient_id),await session.get(Broadcast,1),
                await session.get(ManagedBot,1),await session.get(Contact,1),broadcast_ops,True)
        telegram = Telegram()
        telegram.fail_text=True
        limiter=SimpleNamespace(acquire=AsyncMock(return_value=True),block_bot=AsyncMock())
        with patch.object(delivery,'session_factory',sessions),patch.object(delivery,'load_broadcast_context',context),patch.object(delivery,'bot_client',lambda _:telegram):
            args={'settings':get_settings(),'limiter':limiter,'keyring':SimpleNamespace(decrypt=lambda _:'synthetic'),'storage':Storage()}
            await delivery._process_broadcast_recipient(1,'synthetic',**args)
            async with sessions() as session,session.begin():
                recipient=await session.get(BroadcastRecipient,1)
                assert recipient.completed_operations==1 and recipient.status=='retry'
                recipient.status='processing';recipient.attempts=2;recipient.lease_owner='synthetic';recipient.lease_expires_at=now+timedelta(minutes=5)
            await delivery._process_broadcast_recipient(1,'synthetic',**args)
        assert telegram.albums==[5] and telegram.texts==['Broadcast','Broadcast']
        print(json.dumps({'synthetic_staging':True,'ad_album_files':3,'broadcast_album_files':5,'delay_seconds':90,
            'retry_did_not_resend_album':True,'logical_ad_deliveries':1,'telegram_network_calls':0}))
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
