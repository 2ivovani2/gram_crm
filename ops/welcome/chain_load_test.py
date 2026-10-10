"""Loopback-only five-step workload using real ingestion/processing/delivery.

Requires a fresh, migrated gramly_chain_load_test DB and a dedicated loopback
Valkey. Telegram is an in-process adapter; View analysis is simulated. This
measures local queue behavior, not Telegram/MTProto or production capacity.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import logging
import math
import multiprocessing
import os
import platform
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from aiogram import Bot
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker


async def admit_webhook(
    client: httpx.AsyncClient, path: str, headers: dict[str, str], payload: dict[str, Any],
    statuses: Counter[str],
) -> bool:
    """Retry the same update ID; exhausted/invalid admissions fail the report."""
    for attempt in range(4):
        try:
            response = await client.post(path, headers=headers, json=payload)
        except httpx.TransportError:
            statuses["transport_error"] += 1
        else:
            statuses[str(response.status_code)] += 1
            if response.status_code == 200:
                return True
            if response.status_code != 503:
                return False
        if attempt < 3:
            await asyncio.sleep(0.1 * (attempt + 1))
    return False


def worker_entry(role: str, endpoint: str, ready: Any) -> None:
    """One OS process per existing worker replica, with its own bounded pool."""
    assert make_url(os.environ["WELCOME_DATABASE_URL"]).host == "127.0.0.1"
    assert make_url(os.environ["WELCOME_DATABASE_URL"]).database == "gramly_chain_load_test"
    async def work() -> None:
        import signal
        from collections import defaultdict
        from contextvars import ContextVar

        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer
        from gramly_welcome import db, owner_bot, telegram_client
        from gramly_welcome.models import InboxEvent
        from gramly_welcome.repository import finish_inbox_event
        from gramly_welcome.workers import delivery, events, owner, view
        from gramly_welcome.workers.health import WorkerHealth
        from sqlalchemy import event as sql_event

        profile: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
        operation_started: ContextVar[float | None] = ContextVar("operation_started", default=None)

        def sample(name: str, elapsed: float) -> None:
            values = profile[name]
            values[0] += 1
            values[1] += elapsed
            values[2] = max(values[2], elapsed)

        def checkout(_connection: Any, _record: Any, _proxy: Any) -> None:
            begin = operation_started.get()
            if begin is not None:
                sample("connection_since_operation_start", time.monotonic()-begin)

        def sql_begin(_connection: Any, _cursor: Any, _statement: str, _parameters: Any, context: Any, _many: Any) -> None:
            context.load_started = time.monotonic()

        def sql_end(_connection: Any, _cursor: Any, _statement: str, _parameters: Any, context: Any, _many: Any) -> None:
            sample("sql", time.monotonic()-context.load_started)

        if role in {"delivery", "events"}:
            sql_event.listen(db.engine.sync_engine, "checkout", checkout)
            sql_event.listen(db.engine.sync_engine, "before_cursor_execute", sql_begin)
            sql_event.listen(db.engine.sync_engine, "after_cursor_execute", sql_end)
            original_pool_get = db.engine.sync_engine.pool._do_get

            def pool_get() -> Any:
                begin = time.monotonic()
                try:
                    return original_pool_get()
                finally:
                    sample("pool_wait", time.monotonic() - begin)

            db.engine.sync_engine.pool._do_get = pool_get

        def timed(name: str, function: Any) -> Any:
            async def call(*args: Any, **kwargs: Any) -> Any:
                begin = time.monotonic()
                marker = operation_started.set(begin)
                try:
                    result = await function(*args, **kwargs)
                    if isinstance(result, list):
                        profile[name][3] += len(result)
                    return result
                finally:
                    elapsed = time.monotonic()-begin
                    sample(name, elapsed)
                    operation_started.reset(marker)
            return call

        if role == "delivery":
            for name in ("claim_operation_batch", "claim_delivery_batch", "claim_join_request_batch", "claim_activation_batch",
                         "finalize_due_albums", "load_operation_context", "send_delivery_operation", "finish_operation", "defer_operation",
                         "_process_operation", "_process_delivery", "_process_join_request", "_process_activation"):
                setattr(delivery, name, timed(name, getattr(delivery, name)))
        elif role == "events":
            for name in ("claim_inbox_batch", "process_claimed_batch", "process_claimed_event", "process_event"):
                setattr(events, name, timed(name, getattr(events, name)))

        server = TelegramAPIServer.from_base(endpoint)

        class Pool(telegram_client.TelegramClientPool):
            def __init__(self) -> None:
                super().__init__()
                self.adapter_lock = asyncio.Lock()

            async def acquire(self, token: str) -> tuple[str, Bot]:
                async with self.adapter_lock:
                    key, bot = await super().acquire(token)
                    if bot.session.api != server:
                        await bot.session.close()
                        bot.session = AiohttpSession(api=server)
                    return key, bot

        class Health(WorkerHealth):
            def start(self, port: int = 0) -> Any:
                health_server = super().start(0)
                ready.set()
                return health_server

        telegram_client.telegram_clients = Pool()
        delivery.telegram_clients = telegram_client.telegram_clients
        owner_bot.interface_bot().session = AiohttpSession(api=server)
        for module in (delivery, events, owner):
            module.WorkerHealth = Health  # type: ignore[attr-defined]
        try:
            if role == "view":
                stopping = asyncio.Event()
                asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopping.set)

                async def analysis(event: InboxEvent, worker_id: str, _attempts: int) -> None:
                    await asyncio.sleep(0.05)
                    async with db.independent_session() as session, session.begin():
                        assert await finish_inbox_event(session, event.id, worker_id)

                view.process_claimed_event = analysis
                ready.set()
                await view.consume_view_queue(f"view:isolated:{os.getpid()}", 3, stopping, 0.05,
                                              WorkerHealth({"view": 90}))
            else:
                await {"events": events, "delivery": delivery, "owner": owner}[role].serve()
        finally:
            if profile:
                print(json.dumps({"role":role,"pid":os.getpid(),"profile":{name:{
                    "calls":int(v[0]),"mean":round(v[1]/v[0],6),"maximum":round(v[2],6),"items":int(v[3])
                } for name,v in profile.items()}}), flush=True)
            await telegram_client.telegram_clients.close()
            await owner_bot.interface_bot().session.close()
            await db.engine.dispose()
            await db.owner_engine().dispose()
    os.environ["WELCOME_DATABASE_POOL_SIZE"] = {"events":"3", "delivery":os.environ["GRAMLY_LOAD_DELIVERY_POOL_SIZE"],
        "owner":"8", "view":"2"}[role]
    os.environ["WELCOME_DATABASE_MAX_OVERFLOW"] = "0"
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(work())


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1)], 6)


async def run(args: argparse.Namespace) -> None:
    db_url = args.database_url
    parsed = make_url(db_url)
    assert parsed.host == "127.0.0.1" and parsed.database == "gramly_chain_load_test", "Local dedicated DB required"
    redis_url = make_url(args.valkey_url)
    assert redis_url.host == "127.0.0.1" and redis_url.port == 15551, "Dedicated loopback Valkey required"
    os.environ.update({"WELCOME_DATABASE_URL": db_url, "WELCOME_OWNER_DATABASE_URL": db_url,
        "GRAMLY_LOAD_DELIVERY_POOL_SIZE": str(args.delivery_pool_size),
        "WELCOME_DATABASE_POOL_SIZE": "4", "WELCOME_DATABASE_MAX_OVERFLOW": "0",
        "WELCOME_VALKEY_URL": args.valkey_url, "WELCOME_SEPARATE_OWNER_WORKER": "true",
        "WELCOME_INTERFACE_WEBHOOK_SECRET": "isolated-chain-load", "WELCOME_VIEW_WEBHOOK_SECRET": "isolated-view-load",
        "WELCOME_INTERFACE_BOT_TOKEN": "900000:isolated", "WELCOME_VIEW_BOT_TOKEN": "900001:isolated",
        "WELCOME_WORKER_CONCURRENCY": "3", "WELCOME_OWNER_CONCURRENCY": "2",
        "WELCOME_DELIVERY_LANES": "urgent,standard",
        "WELCOME_TOKEN_ENCRYPTION_KEYS": json.dumps({"1": Fernet.generate_key().decode()})})
    # All application imports happen only after the loopback guard and settings.
    from fastapi import FastAPI
    from gramly_welcome import api, db
    from gramly_welcome.config import get_settings
    from gramly_welcome.crypto import TokenKeyring
    from gramly_welcome.models import (
        Channel,
        Contact,
        ContentFlow,
        ContentFlowVersion,
        ContentStep,
        DeliveryOperation,
        FeatureFlag,
        FlowDelivery,
        GreetingDelivery,
        InboxEvent,
        JoinRequest,
        JoinRequestActivation,
        ManagedBot,
        Owner,
        OwnerReply,
        Plan,
        Subscription,
        WelcomeMessageVersion,
    )
    from redis.asyncio import Redis

    settings = get_settings()
    # Auxiliary queue fixtures model writes from other processes. Sharing the
    # API's bounded pool lets admitted HTTP traffic starve the producer itself,
    # aborting the workload instead of measuring overload through the full hour.
    fixture_engine = db.build_engine(settings.model_copy(update={"database_pool_size": 1}))
    fixture_sessions = async_sessionmaker(fixture_engine, expire_on_commit=False)
    keyring = TokenKeyring.parse(settings.token_encryption_keys)
    received: dict[int, float] = {}
    first_sent: set[int] = set()
    successful_sends: Counter[tuple[int, str]] = Counter()
    phase_greeting_lags: dict[str, list[float]] = {"steady": [], "burst": []}
    greeting_lags: list[float] = []
    owner_received: dict[int, float] = {}
    owner_lags: list[float] = []
    owner_accepted = 0
    view_accepted = 0
    auxiliary_attempted = 0
    auxiliary_failed = 0
    admission_statuses: dict[str, Counter[str]] = {name: Counter() for name in ("chains", "owner", "view")}
    webhook_lags: list[float] = []
    generator_lags: list[float] = []
    accepted = 0
    failed = 0
    attempted = 0
    view_completed = 0
    telegram_failure_until = 0.0
    injected_faults: list[str] = []

    from aiohttp import web

    async def telegram_api(request: Any) -> Any:
        if time.monotonic() < telegram_failure_until:
            return web.json_response({"ok":False,"error_code":500,"description":"Isolated outage"},status=500)
        await asyncio.sleep(0.01)
        method = request.match_info["method"]
        form = await request.post()
        if method == "getMe":
            result = {"id":int(request.match_info["token"].split(":")[0]),"is_bot":True,
                      "first_name":"Isolated","username":"isolated_load_bot"}
        elif method in {"sendMessage","sendPhoto","editMessageText","editMessageCaption"}:
            chat_id = int(form["chat_id"])
            if chat_id in received and method == "sendMessage":
                successful_sends[(chat_id, str(form.get("text", "")))] += 1
            if chat_id in received and chat_id not in first_sent:
                first_sent.add(chat_id)
                lag = time.monotonic()-received[chat_id]
                greeting_lags.append(lag)
                phase = "steady" if received[chat_id]-started < args.seconds else "burst"
                phase_greeting_lags[phase].append(lag)
            if chat_id in owner_received:
                owner_lags.append(time.monotonic()-owner_received.pop(chat_id))
            result = {"message_id":1,"date":int(time.time()),"chat":{"id":chat_id,"type":"private"},
                      "text":form.get("text", "Isolated")}
        elif method in {"approveChatJoinRequest","answerCallbackQuery","deleteMessage","setMyCommands"}:
            result = True
        else:
            raise RuntimeError("Unexpected local Telegram method: "+method)
        return web.json_response({"ok":True,"result":result})

    tg_app = web.Application()
    tg_app.router.add_post("/bot{token}/{method}",telegram_api)
    runner = web.AppRunner(tg_app)
    await runner.setup()
    site = web.TCPSite(runner,"127.0.0.1",0)
    await site.start()
    endpoint = f"http://127.0.0.1:{runner.addresses[0][1]}"
    stopping, producer_stopping = asyncio.Event(), asyncio.Event()
    redis = Redis.from_url(args.valkey_url)
    # This fixed port is a dedicated, guarded load-test container. Reusing a
    # previous run's FSM/backoff state would invalidate the fresh DB fixture.
    await redis.flushdb()
    seeds: list[tuple[int, uuid.UUID, int, int]] = []
    async with db.independent_session() as session, session.begin():
        assert await session.scalar(select(func.count(ManagedBot.id))) == 0, "Fresh DB required"
        flag = await session.get(FeatureFlag, "join_request_greetings")
        assert flag is not None
        flag.enabled, flag.config = True, {}
        business_plan = await session.scalar(select(Plan.id).where(Plan.slug == "business"))
        assert business_plan
        for i in range(26):
            customer = Owner(telegram_id=100 + i)
            session.add(customer)
            await session.flush()
            if args.plan == "business":
                now = datetime.now(UTC)
                session.add(Subscription(owner_id=customer.id, plan_id=business_plan, source="manual",
                    status="active", starts_at=now, ends_at=now+timedelta(days=30)))
            bot = ManagedBot(owner_id=customer.id, public_id=uuid.uuid4(), telegram_id=10000 + i,
                display_name="Isolated", username="isolated_load_bot", token_ciphertext=keyring.encrypt(f"{10000+i}:isolated"),
                webhook_secret="isolated-chain-load", path_secret="isolated", auto_approve=True,
                approval_delay_seconds=30)
            session.add(bot)
            await session.flush()
            flow = ContentFlow(bot_id=bot.id, name="Five steps", kind="welcome")
            legacy = WelcomeMessageVersion(bot_id=bot.id, version=1, author_telegram_id=customer.telegram_id,
                                          payload={"type": "text", "text": "Legacy"})
            session.add_all([flow, legacy])
            await session.flush()
            version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=customer.telegram_id)
            session.add(version)
            await session.flush()
            session.add_all([ContentStep(version_id=version.id, position=j, payload={"type": "text", "text": f"Step {j}"})
                             for j in range(5)])
            for j in range(4):
                channel = Channel(connection_enabled=True, is_active=True, bot_id=bot.id, telegram_id=-100000-i*4-j, title="Isolated", can_invite_users=True,
                                  auto_approve=True, approval_delay_seconds=30)
                session.add(channel)
                await session.flush()
                seeds.append((bot.id, bot.public_id, channel.id, legacy.id))
    app = FastAPI()
    app.include_router(api.router)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "isolated-chain-load"}
    context = multiprocessing.get_context("spawn")
    roles = ("events", "events", *("delivery",) * args.delivery_replicas, "owner", "owner", "view")
    ready_signals = [context.Event() for _ in roles]
    processes = [context.Process(target=worker_entry,args=(role,endpoint,ready))
                 for role, ready in zip(roles, ready_signals, strict=True)]
    for process in processes:
        process.start()
    tasks: list[asyncio.Task[None]] = []
    started = time.monotonic()

    async def chain(client: httpx.AsyncClient, seq: int, scheduled: float) -> None:
        nonlocal accepted, failed, attempted
        attempted += 1
        _bot_id, public_id, _channel_id, _legacy_id = seeds[seq % len(seeds)]
        chat_id = 1_000_000 + seq
        received[chat_id] = time.monotonic()
        generator_lags.append(max(0, received[chat_id] - scheduled))
        payload = {"update_id": seq, "chat_join_request": {"chat": {"id": -100000-seq%len(seeds), "type": "channel", "title": "Isolated"},
            "from": {"id": chat_id, "is_bot": False, "first_name": "Isolated"}, "user_chat_id": chat_id,
            "date": int(time.time())}}
        begin = time.monotonic()
        if await admit_webhook(client, f"/welcome/client/{public_id}/isolated/", headers, payload,
                               admission_statuses["chains"]):
            accepted += 1
        else:
            failed += 1
        webhook_lags.append(time.monotonic() - begin)

    async def auxiliaries(client: httpx.AsyncClient) -> None:
        nonlocal owner_accepted, view_accepted, auxiliary_attempted, auxiliary_failed
        i = 0
        while not producer_stopping.is_set():
            now = datetime.now(UTC)
            bot_id, _public_id, channel_id, legacy_id = seeds[i % len(seeds)]
            async with fixture_sessions() as session, session.begin():
                contacts = [Contact(bot_id=bot_id, telegram_id=2_000_000_000 + i*3+j, first_name="Auxiliary", bot_started=True)
                            for j in range(3)]
                session.add_all(contacts)
                await session.flush()
                session.add(GreetingDelivery(bot_id=bot_id, channel_id=channel_id, contact_id=contacts[0].id,
                    version_id=legacy_id, event_key=f"aux:{i}", due_at=now))
                request = JoinRequest(bot_id=bot_id, channel_id=channel_id, contact_id=contacts[1].id,
                    telegram_update_id=1_000_000_000+i*2, status="scheduled", due_at=now)
                activation_request = JoinRequest(bot_id=bot_id, channel_id=channel_id, contact_id=contacts[2].id,
                    telegram_update_id=1_000_000_001+i*2, user_chat_id=contacts[2].telegram_id,
                    message_window_expires_at=now+timedelta(minutes=5))
                session.add_all([request, activation_request])
                await session.flush()
                session.add(JoinRequestActivation(public_id=uuid.uuid4(), join_request_id=activation_request.id,
                    bot_id=bot_id, contact_id=contacts[2].id, token_digest="isolated", due_at=now, expires_at=now+timedelta(minutes=5)))
            auxiliary_attempted += 1
            actor = 100 + i % 26
            # Preserve the oldest unanswered interaction; repeated input must
            # never make an already-late owner reply appear fresh.
            owner_received.setdefault(actor, time.monotonic())
            owner_ok = await admit_webhook(client, "/welcome/webhook/", headers, {"update_id": 2_000_000_000+i,
                "message": {"message_id": i+1, "date": int(time.time()), "from": {"id": actor, "is_bot": False, "first_name": "Owner"},
                            "chat": {"id": actor, "type": "private"}, "text": "/start"}}, admission_statuses["owner"])
            owner_accepted += int(owner_ok)
            view_ok = await admit_webhook(client, "/welcome/view/webhook/",
                {"X-Telegram-Bot-Api-Secret-Token": "isolated-view-load"},
                {"update_id": 3_000_000_000+i, "message": {"from": {"id": actor}}}, admission_statuses["view"])
            view_accepted += int(view_ok)
            auxiliary_failed += int(not owner_ok) + int(not view_ok)
            i += 1
            await asyncio.sleep(1)

    async def faults() -> None:
        nonlocal telegram_failure_until
        if args.no_faults:
            return
        await asyncio.sleep(min(15, args.seconds/3))
        telegram_failure_until = time.monotonic()+2
        injected_faults.append("Telegram network outage2s")
        await asyncio.sleep(5)
        if args.valkey_pause_mode == "commands":
            # The same loopback-only stand can run without a Docker socket.
            # ALL blocks command processing and automatically expires in 2s.
            await redis.execute_command("CLIENT", "PAUSE", 2000, "ALL")
            injected_faults.append("Dedicated Valkey command processing unavailable2s")
            await asyncio.sleep(2)
            return
        inspect = await asyncio.create_subprocess_exec("docker","inspect","gramly-chain-load-valkey",
            stdout=asyncio.subprocess.PIPE)
        output, _ = await inspect.communicate()
        assert inspect.returncode == 0
        container = json.loads(output)[0]
        assert container["HostConfig"]["PortBindings"]["6379/tcp"] == [{"HostIp":"127.0.0.1","HostPort":"15551"}]
        async def action(verb: str) -> None:
            child = await asyncio.create_subprocess_exec("docker",verb,container["Id"],stdout=asyncio.subprocess.DEVNULL)
            assert await child.wait() == 0
        await action("pause")
        injected_faults.append("Dedicated Valkey outage2s")
        try:
            await asyncio.sleep(2)
        finally:
            await action("unpause")

    async def progress() -> None:
        while not stopping.is_set():
            await asyncio.sleep(60)
            print(json.dumps({"elapsed":round(time.monotonic()-started), "accepted":accepted,
                "greeted":len(first_sent), "owner_p95":percentile(owner_lags,.95), "webhook_p99":percentile(webhook_lags,.99)}), flush=True)

    pending: set[asyncio.Task[None]] = set()
    result: dict[str, Any] = {}
    try:
        async with asyncio.timeout(60):
            while not all(ready.is_set() for ready in ready_signals):
                assert all(process.is_alive() for process in processes), "Worker failed during startup"
                await asyncio.sleep(0.1)
        # Measure capacity only after every existing replica is ready; startup
        # imports must not compete with the timed producer on this same host.
        started = time.monotonic()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated") as client:
            fault_task = asyncio.create_task(faults())
            aux_task = asyncio.create_task(auxiliaries(client))
            tasks += [aux_task, fault_task, asyncio.create_task(progress())]
            seq = 1
            scheduled = started
            for duration, rate in ((args.seconds,43), (args.burst_seconds,86)):
                phase_end = scheduled + duration
                while scheduled < phase_end:
                    await asyncio.sleep(max(0, scheduled-time.monotonic()))
                    pending.add(asyncio.create_task(chain(client,seq,scheduled)))
                    seq += 1
                    scheduled += 1/rate
                    done = {task for task in pending if task.done()}
                    pending.difference_update(done)
                    for task in done:
                        task.result()
                    assert len(pending) < 1000, "Load generator cannot maintain profile"
                    for process in processes:
                        assert process.is_alive(), f"Worker process stopped: {process.exitcode}"
                    for task in tasks:
                        if task.done():
                            task.result()
                            if task is not fault_task:
                                raise RuntimeError("A workload task stopped")
            await asyncio.gather(*pending)
            producer_stopping.set()
            await aux_task
            async with asyncio.timeout(180):
                while True:
                    async with db.independent_session() as session:
                        incomplete = await session.scalar(select(func.count(DeliveryOperation.id)).where(
                            DeliveryOperation.status.not_in(("sent","failed","cancelled"))))
                        inbox = await session.scalar(select(func.count(InboxEvent.id)).where(InboxEvent.status!="completed"))
                        greeting = await session.scalar(select(func.count(GreetingDelivery.id)).where(
                            GreetingDelivery.status.in_(("scheduled", "processing", "retry"))))
                        approvals = await session.scalar(select(func.count(JoinRequest.id)).where(
                            JoinRequest.status.in_(("scheduled", "processing", "retry"))))
                        activations = await session.scalar(select(func.count(JoinRequestActivation.id)).where(
                            JoinRequestActivation.status.in_(("pending", "processing"))))
                        replies = await session.scalar(select(func.count(OwnerReply.update_id)).where(
                            OwnerReply.status.in_(("pending", "retry", "sending"))))
                    if incomplete == 0 and inbox == 0 and greeting == 0 and approvals == 0 and activations == 0 and replies == 0:
                        break
                    await asyncio.sleep(1)
        async with db.independent_session() as session:
            persisted = int(await session.scalar(select(func.count(InboxEvent.id)).where(InboxEvent.bot_id.is_not(None))) or 0)
            flows = int(await session.scalar(select(func.count(FlowDelivery.id))) or 0)
            sent = int(await session.scalar(select(func.count(DeliveryOperation.id)).where(DeliveryOperation.status=="sent")) or 0)
            expired = int(await session.scalar(select(func.count(func.distinct(DeliveryOperation.flow_delivery_id))).where(
                DeliveryOperation.error=="join_request_window_expired")) or 0)
            view_completed = int(await session.scalar(select(func.count(InboxEvent.id)).where(
                InboxEvent.source_key=="view", InboxEvent.status=="completed")) or 0)
            operations = int(await session.scalar(select(func.count(DeliveryOperation.id))) or 0)
            owner_replies = int(await session.scalar(select(func.count(OwnerReply.update_id)).where(OwnerReply.status=="delivered")) or 0)
            owner_persisted = int(await session.scalar(select(func.count(InboxEvent.id)).where(InboxEvent.source_key=="interface")) or 0)
            owner_uncertain = int(await session.scalar(select(func.count(OwnerReply.update_id)).where(OwnerReply.status=="uncertain")) or 0)
            legacy_sent = int(await session.scalar(select(func.count(GreetingDelivery.id)).where(GreetingDelivery.status=="sent")) or 0)
            activation_sent = int(await session.scalar(select(func.count(JoinRequestActivation.id)).where(JoinRequestActivation.status=="sent")) or 0)
            auxiliary_approved = int(await session.scalar(select(func.count(JoinRequest.id)).where(
                JoinRequest.status=="approved", JoinRequest.telegram_update_id>=1_000_000_000,
                JoinRequest.telegram_update_id % 2 == 0)) or 0)
            main_approved = int(await session.scalar(select(func.count(JoinRequest.id)).where(
                JoinRequest.status=="approved", JoinRequest.telegram_update_id<1_000_000_000)) or 0)
        result = {"profile":{"steady_seconds":args.seconds,"chains_per_second":43,"burst_seconds":args.burst_seconds,"burst_rate":86},
            "attempted":attempted,"accepted":accepted,"failed":failed,"persisted":persisted,"flows":flows,"operations_sent":sent,
            "lost_committed":max(0,accepted-persisted),"expired_greetings":expired,"owner_replies":owner_replies,"view_completed":view_completed,
            "owner_p95":percentile(owner_lags,.95),"greeting_p95":percentile(greeting_lags,.95),"greeting_p99":percentile(greeting_lags,.99),
            "webhook_p99":percentile(webhook_lags,.99),"generator_lag_p99":percentile(generator_lags,.99),
            "faults":injected_faults,"external_work":"Telegram and View simulated","delivery_concurrency":settings.delivery_concurrency,"delivery_replicas":args.delivery_replicas,"channels":104}
        result["duplicate_successful_sends"] = sum(count-1 for count in successful_sends.values())
        result["greetings_by_phase"] = {name: {"count": len(values), "p95": percentile(values,.95),
            "p99": percentile(values,.99)} for name, values in phase_greeting_lags.items()}
        result["operations_per_chain"] = operations/accepted if accepted else None
        result["plan"] = args.plan
        result["delivery_pool_size"] = args.delivery_pool_size
        result["full_duration_with_faults"] = args.seconds>=3600 and args.burst_seconds>=600 and not args.no_faults
        result["source_sha256"] = source_sha256
        result["owner_accepted"] = owner_accepted
        result["view_accepted"] = view_accepted
        result["auxiliary_admission_failures"] = auxiliary_failed
        result["admission_statuses"] = {name: dict(counts) for name, counts in admission_statuses.items()}
        result["owner_lost_committed"] = max(0, owner_accepted-owner_persisted)
        result["owner_uncertain"] = owner_uncertain
        result["urgent_auxiliaries"] = {"accepted": auxiliary_attempted, "legacy_sent": legacy_sent,
            "activation_sent": activation_sent, "approvals": auxiliary_approved}
        result["main_approvals"] = main_approved
        result["runtime"] = {"python": platform.python_version(), "machine": platform.machine(),
            "packages": {name: importlib.metadata.version(name) for name in (
                "aiogram", "aiohttp", "asyncpg", "SQLAlchemy", "fastapi", "redis", "cryptography")},
            "worker_replicas": {role: roles.count(role) for role in set(roles)}}
        # Undelivered accepted owner updates occupy the tail; do not compute
        # a falsely good p95 from only the responses that arrived.
        if len(owner_lags) < math.ceil(owner_accepted*.95):
            result["owner_p95"] = None
        elif owner_accepted:
            result["owner_p95"] = round(sorted(owner_lags)[math.ceil(owner_accepted*.95)-1],6)
        result["passed"] = (failed==0 and persisted==accepted and flows==accepted and sent==operations and expired==0
            and result["duplicate_successful_sends"]==0
            and result["owner_lost_committed"]==0
            and auxiliary_failed==0 and view_completed==view_accepted and main_approved==accepted
            and legacy_sent==auxiliary_attempted and activation_sent==auxiliary_attempted and auxiliary_approved==auxiliary_attempted
            and (result["owner_p95"] or math.inf)<=5 and (result["greeting_p95"] or math.inf)<=5
            and (result["greeting_p99"] or math.inf)<=15 and (result["webhook_p99"] or math.inf)<=.25)
        print(json.dumps(result),flush=True)
        Path(args.report).write_text(json.dumps(result,indent=2)+"\n")
        assert result["passed"], "Local workload did not meet the acceptance criteria"
    except BaseException as exc:
        if not result:
            partial = {"passed":False,"incomplete":True,"exception":type(exc).__name__,
                "elapsed":round(time.monotonic()-started),"accepted":accepted,"greeted":len(first_sent),
                "owner_p95":percentile(owner_lags,.95),"greeting_p95":percentile(greeting_lags,.95),
                "greeting_p99":percentile(greeting_lags,.99),"webhook_p99":percentile(webhook_lags,.99),
                "generator_lag_p99":percentile(generator_lags,.99),"external_work":"Telegram and View simulated"}
            Path(args.report).write_text(json.dumps(partial,indent=2)+"\n")
            print(json.dumps(partial),flush=True)
        raise
    finally:
        stopping.set()
        for task in [*tasks,*pending]:
            task.cancel()
        await asyncio.gather(*tasks,*pending,return_exceptions=True)
        for process in processes:
            if process.is_alive():
                process.terminate()
        for process in processes:
            await asyncio.to_thread(process.join,5)
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join)
        await runner.cleanup()
        await redis.aclose()
        await db.engine.dispose()
        await db.owner_engine().dispose()
        await fixture_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url",required=True)
    parser.add_argument("--valkey-url",default="redis://127.0.0.1:15551/0")
    parser.add_argument("--seconds",type=int,default=3600)
    parser.add_argument("--burst-seconds",type=int,default=600)
    parser.add_argument("--no-faults",action="store_true",help="Separate healthy-capacity measurement; failure test remains required")
    parser.add_argument("--valkey-pause-mode", choices=("container", "commands"), default="container",
                        help="Isolated stand fault injection; commands mode needs no Docker socket")
    parser.add_argument("--plan",choices=("business","free"),default="business",help="Free adds a sixth advertising operation")
    parser.add_argument("--delivery-pool-size",type=int,choices=(4,8,16),default=4,help="Isolated pool measurement; production pool is unchanged")
    parser.add_argument("--delivery-replicas",type=int,choices=(2,4),default=2,help="Local measurement within existing KEDA limits; production replica settings are unchanged")
    parser.add_argument("--report",default="/private/tmp/gramly-chain-load-result.json")
    logging.basicConfig(level=logging.ERROR)
    source_digest = hashlib.sha256()
    source_root = Path(__file__).resolve().parents[2]
    project_root = source_root / "services/welcome"
    if not (project_root / "pyproject.toml").is_file():
        project_root = source_root  # Production image keeps src/ and pyproject.toml in /app.
    for source in sorted((project_root/"src").rglob("*.py")) + [project_root/"pyproject.toml", Path(__file__).resolve()]:
        relative = (Path("ops/welcome/chain_load_test.py") if source == Path(__file__).resolve()
                    else Path("services/welcome") / source.relative_to(project_root))
        source_digest.update(str(relative).encode())
        source_digest.update(source.read_bytes())
    source_sha256 = source_digest.hexdigest()
    asyncio.run(run(parser.parse_args()))
