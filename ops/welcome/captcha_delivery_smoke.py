"""Immutable-image staging check: isolated schema, fake Telegram, no customer data."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery
from gramly_welcome.audience import (
    answer_challenge,
    build_subscribe_token,
    contact_reachable,
    verify_subscribe_token,
)
from gramly_welcome.config import get_settings
from gramly_welcome.dashboard_collect import publish, sample
from gramly_welcome.models import (
    Base,
    ClientMessage,
    Contact,
    DashboardSnapshot,
    DeliveryHistoryDaily,
    InboxEvent,
    ManagedBot,
    Owner,
    SubscriberChallenge,
)
from gramly_welcome.owner_repository import set_audience_captcha
from gramly_welcome.processor import process_event
from gramly_welcome.workers import events
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main():
    url = make_url(get_settings().database_url)
    assert url.database == "gramly_welcome_staging", "Staging database required"
    url = url.set(host="gramly-crm-postgres-rw.gramly-crm.svc.cluster.local", port=5432)
    schema = "captcha_smoke_" + uuid4().hex
    engine = create_async_engine(url, pool_size=1, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema, "statement_timeout": "2000"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    acknowledgements = []

    class Telegram:
        async def answer_callback_query(self, query_id):
            assert engine.pool.checkedout() == 0, "Telegram acknowledgement held DB connection"
            acknowledgements.append(query_id)
            if query_id == "expired-query":
                raise TelegramBadRequest(method=AnswerCallbackQuery(callback_query_id=query_id),
                                         message="query is too old")

    class Pool:
        async def acquire(self, _token):
            return "synthetic", Telegram()

        async def release(self, _key):
            pass

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(ManagedBot(id=1, public_id=uuid4(), owner_id=1, telegram_id=10, display_name="Synthetic",
                token_ciphertext="synthetic", webhook_secret="synthetic", path_secret="synthetic"))
            await session.flush()
            session.add(Contact(id=1, bot_id=1, telegram_id=20, bot_started=True,
                                personal_dialog_started_at=now, delivery_status="live"))
            await session.flush()
            challenge = SubscriberChallenge(bot_id=1, contact_id=1, answer="⭐", options=["⭐", "🦖"],
                                            expires_at=now + timedelta(minutes=10))
            session.add(challenge)
            await session.flush()
            token = str(challenge.public_token)
            event = InboxEvent(bot_id=1, source_key="synthetic", update_id=1, status="processing",
                attempts=1, lease_owner="synthetic", lease_expires_at=now + timedelta(minutes=1),
                payload={"callback_query": {"id": "expired-query", "from": {"id": 20},
                                             "data": f"consent:{token}:⭐"}})
            session.add(event)
        keyring = SimpleNamespace(decrypt=lambda _ciphertext: "synthetic")
        with patch.object(events, "session_factory", sessions), patch.object(events, "telegram_clients", Pool()), \
                patch.object(events.TokenKeyring, "parse", return_value=keyring):
            await events.process_claimed_event(event, "synthetic", 3)
        async with sessions() as session, session.begin():
            stored_event = await session.get(InboxEvent, event.id)
            assert stored_event.status == "completed", "Failed acknowledgement retried business operation"
            assert await answer_challenge(session, bot_id=1, contact_id=1,
                                          public_token=token, answer="⭐") == "invalid"
            assert await session.scalar(select(func.count(ClientMessage.id))) == 1
            session.add(DeliveryHistoryDaily(bot_id=1, channel_id=0, version_id=0,
                day=now.astimezone(ZoneInfo("Europe/Minsk")).date(), status="completed", count=3_000_000_000))
        async with sessions() as session, session.begin():
            bot = await set_audience_captcha(session, owner_id=1, bot_id=1, enabled=True)
            old = await session.get(Contact, 1)
            assert contact_reachable(bot, old), "Existing audience lost access"
        private = {"message": {"from": {"id": 21}, "chat": {"type": "private", "id": 21}, "text": "/start"}}
        async with sessions() as session, session.begin():
            await process_event(session, InboxEvent(bot_id=1, update_id=2, payload=private))
            await process_event(session, InboxEvent(bot_id=1, update_id=3, payload=private))
            fresh = await session.scalar(select(Contact).where(Contact.telegram_id == 21))
            bot = await session.get(ManagedBot, 1)
            assert not contact_reachable(bot, fresh)
            pending = list(await session.scalars(select(SubscriberChallenge).where(
                SubscriberChallenge.contact_id == fresh.id)))
            assert len(pending) == 1
            assert await answer_challenge(session, bot_id=1, contact_id=fresh.id,
                public_token=str(pending[0].public_token), answer=pending[0].answer) == "passed"
            await session.refresh(fresh)
            assert contact_reachable(bot, fresh)
        async with sessions() as session, session.begin():
            await set_audience_captcha(session, owner_id=1, bot_id=1, enabled=False)
        async with sessions() as session, session.begin():
            private["message"]["from"]["id"] = 22
            private["message"]["chat"]["id"] = 22
            await process_event(session, InboxEvent(bot_id=1, update_id=4, payload=private))
            fresh = await session.scalar(select(Contact).where(Contact.telegram_id == 22))
            bot = await session.get(ManagedBot, 1)
            assert contact_reachable(bot, fresh)
        async with sessions() as session:
            data = await sample(session, "hello", "usage",
                {"since": now - timedelta(days=1), "until": now, "days": 7, "product": "hello"})
            assert sum(row["value"] for row in data["totals"]) == 3_000_000_000
            assert all(type(row["value"]) is int for row in data["series"] + data["totals"])
        data["money_control"] = Decimal("12.34")
        cache = AsyncMock()
        await publish(sessions, cache, "hello:7:usage", data, now)
        cached = json.loads(cache.set.call_args.args[1])["data"]
        async with sessions() as session:
            stored = await session.get(DashboardSnapshot, "hello:7:usage")
            assert stored.payload == cached
        assert type(cached["totals"][0]["value"]) is int
        assert cached["money_control"] == "12.34"
        assert verify_subscribe_token(build_subscribe_token(1, 1, "synthetic") + "⭐", "synthetic") is None
        assert acknowledgements == ["expired-query"]
        print(json.dumps({"synthetic_staging": True, "emoji_captcha": True, "repeat_effects": 1,
            "ack_outside_transaction": True, "ack_failure_did_not_retry_business": True,
            "per_bot_captcha_toggle": True, "existing_audience_preserved": True,
            "dashboard_numeric_counts": True, "money_format_preserved": True, "telegram_network_calls": 0}))
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
