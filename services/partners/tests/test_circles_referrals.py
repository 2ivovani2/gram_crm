import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from test_circles import catalog, context, tap

from gramly_partners import circles_payments
from gramly_partners import circles_referrals as ref
from gramly_partners.auth import resource_permission
from gramly_partners.circles_models import Customer, Order
from gramly_partners.circles_referral_analytics import financial_fact, report
from gramly_partners.circles_referral_models import (
    ReferralEntry,
    ReferralPayout,
    ReferralRate,
    ReferralSale,
    ReferralWallet,
)
from gramly_partners.circles_ui import menu
from gramly_partners.models import Outbox, utcnow

ADDRESS = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"


async def setup(app):
    sessions, settings, keys = context(app)
    settings.circles_referrals_enabled = True
    settings.circles_referrals_started_at = utcnow() - timedelta(days=40)
    settings.circles_referral_admin_id = 999
    settings.circles_direct_sales = True
    _, _, pack, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session:
        inviter = await session.scalar(select(Customer).where(Customer.telegram_id == 301))
        inviter_id = inviter.id
    await tap(sessions, settings, keys, 302, text=f"/start ref_{inviter_id}")
    async with sessions() as session, session.begin():
        session.add(ReferralRate(is_test=True, values={"RUB": "100", "USD": "1.02"}, source_at=utcnow()))
        buyer = await session.scalar(select(Customer).where(Customer.telegram_id == 302))
        return sessions, settings, keys, inviter_id, buyer.id, pack


async def sale(sessions, settings, keys, buyer_id, pack, *, provider="crypto_pay", amount=10000, currency="USD", days=0):
    async with sessions() as session, session.begin():
        user = await session.get(Customer, buyer_id, with_for_update=True)
        order = Order(customer_id=user.id, pack_id=pack, kind="views", units=10, is_test=True, provider=provider,
            price_cents=amount if provider == "crypto_pay" else None,
            stars_amount=amount if provider == "telegram_stars" else None,
            gateway_amount=amount if provider == "hosted" else None,
            gateway_currency=currency if provider == "hosted" else None,
            gateway_method="sbp" if provider == "hosted" else None,
            expires_at=utcnow() + timedelta(hours=1), status="pending")
        session.add(order)
        await session.flush()
        await circles_payments.fulfill(session, keys, user, order, utcnow() - timedelta(days=days), uuid4().hex, settings=settings)
        return order.id


async def settle(sessions, settings, keys, now=None):
    async with sessions() as session, session.begin():
        return await ref.settle_one(session, settings, keys, now)


@pytest.mark.parametrize("value, expected", [("1.000001", 1000001), ("0,1", 100000), ("1500", 1500000000)])
def test_exact_amount(value, expected):
    assert ref.micro(value) == expected
    assert ref.micro(ref.money(expected)) == expected


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0", "0.0000001", "1000000001", "one"])
def test_invalid_amount(value):
    with pytest.raises(HTTPException):
        ref.micro(value)


def test_address_and_permissions():
    assert ref.address_valid(ADDRESS)
    assert not ref.address_valid(ADDRESS[:-1] + "1")
    assert not ref.address_valid("0x" + "a" * 40)
    assert resource_permission("circles/referral-payouts/a/actions", "POST") == "payouts.manage"
    assert resource_permission("circles/referrals/entries", "GET") == "analytics.view"
    assert any("Реферальная программа" == b["text"] for row in menu(referrals_enabled=True)["inline_keyboard"] for b in row)


@pytest.mark.parametrize("provider,amount,currency,expected", [
    ("crypto_pay", 10000, "USD", 98039215), ("hosted", 10000, "RUB", 1000000),
    ("hosted", 10000, "USD", 98039215), ("telegram_stars", 1000, "XTR", 12745098)])
async def test_all_methods_immutable_base_and_hold(app, provider, amount, currency, expected):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    ident = await sale(sessions, settings, keys, buyer, pack, provider=provider, amount=amount, currency=currency)
    assert await settle(sessions, settings, keys)
    async with sessions() as session:
        item = await session.get(ReferralSale, ident)
        row = await session.get(ReferralWallet, owner)
        assert item.base_micro == expected
        assert row.pending == expected * 80 // 100
        assert item.policy_version == "80-20-v2:0.013"
        event = await session.scalar(select(ReferralEntry).where(ReferralEntry.order_id == ident))
        assert event.metrics["gramly_micro"] == expected - row.pending
        assert row.balance == 0
        assert item.hold_until - item.paid_at == timedelta(days=21 if currency == "XTR" else 7)
        assert Decimal(item.valuation["USD"]) != 1
        assert item.stars_rate == "0.013"
    assert not await settle(sessions, settings, keys)


@pytest.mark.parametrize("policy,percent", [("65-35-v1:0.013", 65), ("80-20-v2:0.013", 80)])
async def test_saved_share_survives_delayed_valuation_duplicate_and_refund(app, policy, percent):
    import json
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    ident = await sale(sessions, settings, keys, buyer, pack, amount=103)
    async with sessions() as session, session.begin():
        item = await session.get(ReferralSale, ident)
        item.policy_version = policy
    async with sessions() as session, session.begin():
        user, order = await session.get(Customer, buyer), await session.get(Order, ident)
        await ref.obligation(session, settings, user, order, order.paid_at)
        assert (await session.get(ReferralSale, ident)).policy_version == policy
    await settle(sessions, settings, keys)
    async with sessions() as session:
        item = await session.get(ReferralSale, ident)
        original = item.base_micro * percent // 100
        assert item.commission_micro == original
        notices = [json.loads(keys.decrypt(row.payload_ciphertext)).get("text", "") for row in
            await session.scalars(select(Outbox).where(Outbox.chat_id == 301))]
        assert any(f"Ваш заработок · {percent}%:" in text for text in notices)
    async with sessions() as session, session.begin():
        await ref.refund(session, ident, cumulative_amount=51)
    await settle(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(ReferralWallet, owner)).pending == original - original * 51 // 103
        assert (await session.get(ReferralSale, ident)).commission_micro == original
    assert not await settle(sessions, settings, keys)


async def test_referrer_is_first_start_only_and_no_extra_trials(app):
    sessions, settings, keys, owner, buyer, _ = await setup(app)
    await tap(sessions, settings, keys, 302, text="/start ref_999999")
    await tap(sessions, settings, keys, 301, text=f"/start ref_{owner}")
    async with sessions() as session:
        assert (await session.get(Customer, buyer)).inviter_id == owner
        assert (await session.get(Customer, owner)).inviter_id is None
        assert (await session.get(Customer, buyer)).trial_remaining == 2


async def joined_notices(sessions, keys):
    import json
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.chat_id == 301).order_by(Outbox.id)))
        return [(row, payload) for row in rows
                if "У вас новый реферал" in (payload := json.loads(keys.decrypt(row.payload_ciphertext))).get("text", "")]


async def test_join_notification_once_for_concurrent_and_repeated_starts(app):
    sessions, settings, keys, owner, _, _ = await setup(app)
    assert len(await joined_notices(sessions, keys)) == 1
    await asyncio.gather(*(tap(sessions, settings, keys, 303, text=f"/start ref_{owner}") for _ in range(2)))
    await tap(sessions, settings, keys, 303, text=f"/start ref_{owner}")
    notices = await joined_notices(sessions, keys)
    assert len(notices) == 2
    payload = notices[-1][1]
    assert payload["parse_mode"] == "HTML" and "<tg-emoji" in payload["text"] and "<b>80%</b>" in payload["text"]
    assert "303" not in payload["text"] and "reader" not in payload["text"]
    assert payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "circles:referrals"


@pytest.mark.parametrize("case", ["existing", "self", "invalid", "other_realm", "disabled", "opted_out", "blocked"])
async def test_join_notification_only_for_eligible_new_referrals(app, case):
    sessions, settings, keys, owner, _, _ = await setup(app)
    actor, referral = (301 if case == "self" else 303), owner
    if case == "existing":
        await tap(sessions, settings, keys, actor)
    if case == "invalid":
        referral = 999999
    async with sessions() as session, session.begin():
        inviter = await session.get(Customer, owner)
        if case == "other_realm":
            inviter.is_test = False
        if case == "opted_out":
            inviter.opted_in = False
        if case == "blocked":
            inviter.delivery_blocked = True
    if case == "disabled":
        settings.circles_referrals_enabled = False
    await tap(sessions, settings, keys, actor, text=f"/start ref_{referral}")
    assert len(await joined_notices(sessions, keys)) == 1


async def test_join_notice_and_referral_roll_back_together(app):
    from gramly_partners.circles_bot import customer
    sessions, settings, keys, owner, _, _ = await setup(app)
    with pytest.raises(RuntimeError, match="rollback"):
        async with sessions() as session, session.begin():
            await customer(session, {"id": 303}, True, utcnow(), f"ref_{owner}", keyring=keys, direct=True)
            raise RuntimeError("rollback")
    assert len(await joined_notices(sessions, keys)) == 1
    async with sessions() as session:
        assert await session.scalar(select(Customer.id).where(Customer.telegram_id == 303)) is None
    await tap(sessions, settings, keys, 303, text=f"/start ref_{owner}")
    assert len(await joined_notices(sessions, keys)) == 2


async def test_join_notice_waits_for_inviter_start_in_current_bot(app):
    from test_interface_transport import move
    sessions, settings, keys, owner, _, _ = await setup(app)
    move(sessions, settings)
    await tap(sessions, settings, keys, 303, text=f"/start ref_{owner}")
    rows = [(r, p) for r, p in await joined_notices(sessions, keys) if r.interface_bot_id == settings.interface_bot_id]
    assert len(rows) == 1 and rows[0][0].status == "waiting_start"


async def test_duplicate_fulfillment_creates_one_obligation(app):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    ident = await sale(sessions, settings, keys, buyer, pack)
    async with sessions() as session, session.begin():
        user, order = await session.get(Customer, buyer), await session.get(Order, ident)
        await ref.obligation(session, settings, user, order, order.paid_at)
    await asyncio.gather(settle(sessions, settings, keys), settle(sessions, settings, keys))
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ReferralSale)) == 1
        assert await session.scalar(select(func.count()).select_from(ReferralEntry).where(ReferralEntry.kind == "commission")) == 1


async def test_missing_rate_does_not_block_purchase_and_no_backfill(app):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    async with sessions() as session, session.begin():
        (await session.get(ReferralRate, True)).source_at = utcnow() - timedelta(minutes=6)
    ident = await sale(sessions, settings, keys, buyer, pack)
    assert await settle(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(Order, ident)).status == "paid"
        assert (await session.get(Customer, buyer)).views == 10
        assert (await session.get(ReferralSale, ident)).base_micro is None
    settings.circles_referrals_started_at = utcnow() + timedelta(hours=1)
    old = await sale(sessions, settings, keys, buyer, pack)
    async with sessions() as session:
        assert await session.get(ReferralSale, old) is None


async def funded(app):
    values = await setup(app)
    sessions, settings, keys, owner, buyer, pack = values
    ident = await sale(sessions, settings, keys, buyer, pack, days=8)
    await settle(sessions, settings, keys)
    return *values, ident


async def request(sessions, settings, keys, owner, token=None, amount=20_000_000):
    async with sessions() as session, session.begin():
        user = await session.get(Customer, owner)
        row = await ref.wallet(session, owner)
        payout = await ref.request_payout(session, settings, keys, user, amount, ADDRESS, token or uuid4().hex, row.revision)
        return payout.id


async def act(sessions, settings, keys, ident, action, revision, **kwargs):
    async with sessions() as session, session.begin():
        return await ref.payout_action(session, settings, keys, ident, action, revision, actor="test-operator", **kwargs)


async def test_withdraw_reserve_manual_paid_and_debt_after_refund(app):
    sessions, settings, keys, owner, buyer, pack, ident = await funded(app)
    payout = await request(sessions, settings, keys, owner)
    await act(sessions, settings, keys, payout, "take", 1)
    await act(sessions, settings, keys, payout, "paid", 2, tx_hash="a" * 64, fee_micro=1_000_000)
    with pytest.raises(HTTPException):
        await act(sessions, settings, keys, payout, "paid", 2, tx_hash="a" * 64)
    async with sessions() as session, session.begin():
        await ref.refund(session, ident)
        await ref.refund(session, ident)
    await settle(sessions, settings, keys)
    async with sessions() as session:
        row = await session.get(ReferralWallet, owner)
        assert row.pending == 0 and row.reserved == 0 and row.paid == 20_000_000
        assert row.balance == -20_000_000
        assert (await session.get(ReferralPayout, payout)).network_fee_micro == 1_000_000
        assert await session.scalar(select(func.count()).select_from(ReferralEntry).where(ReferralEntry.kind == "refund")) == 1
        assert (await session.get(Customer, buyer)).views == 10


@pytest.mark.parametrize("processing", [False, True])
async def test_refund_cancels_requested_but_preserves_inflight_reserve(app, processing):
    sessions, settings, keys, owner, buyer, pack, ident = await funded(app)
    payout = await request(sessions, settings, keys, owner)
    if processing:
        await act(sessions, settings, keys, payout, "take", 1)
    async with sessions() as session, session.begin():
        await ref.refund(session, ident)
    await settle(sessions, settings, keys)
    async with sessions() as session:
        row = await session.get(ReferralPayout, payout)
        owner_row = await session.get(ReferralWallet, owner)
        assert row.status == ("review" if processing else "cancelled")
        assert owner_row.reserved == (20_000_000 if processing else 0)
    if processing:
        with pytest.raises(HTTPException):
            await act(sessions, settings, keys, payout, "reject", row.revision, reason="not sent")


async def test_partial_refunds_round_cumulatively_and_hold_reversal(app):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    ident = await sale(sessions, settings, keys, buyer, pack, amount=103)
    await settle(sessions, settings, keys)
    for amount in (1, 2, 103, 103):
        async with sessions() as session, session.begin():
            await ref.refund(session, ident, cumulative_amount=amount)
        await settle(sessions, settings, keys)
    async with sessions() as session:
        row = await session.get(ReferralWallet, owner)
        assert row.pending == row.balance == 0


async def test_minimum_currency_stale_rate_and_parallel_requests(app):
    sessions, settings, keys, owner, buyer, pack, _ = await funded(app)
    with pytest.raises(HTTPException, match="1500"):
        await request(sessions, settings, keys, owner, amount=14_999_999)
    results = await asyncio.gather(request(sessions, settings, keys, owner), request(sessions, settings, keys, owner), return_exceptions=True)
    assert sum(isinstance(r, str) for r in results) == 1
    assert sum(isinstance(r, HTTPException) for r in results) == 1
    ident = next(r for r in results if isinstance(r, str))
    await act(sessions, settings, keys, ident, "reject", 1, reason="Неверные реквизиты")
    async with sessions() as session:
        row = await session.get(ReferralWallet, owner)
        assert row.reserved == 0


async def test_incremental_report_is_idempotent_and_preserves_unknown_costs(app):
    sessions, settings, keys, owner, buyer, pack, ident = await funded(app)
    async with sessions() as session, session.begin():
        entries = list(await session.scalars(select(ReferralEntry).order_by(ReferralEntry.id)))
        for row in entries:
            await financial_fact(session, str(row.id))
            await financial_fact(session, str(row.id))
        data = await report(session, 7, True, utcnow())
        assert data["period"]["sales"] == 1
        assert data["period"]["first_payers"] == 1
        assert data["period"]["invited"] == 1
        assert data["costs_complete"] is False
        assert data["liabilities_micro"] == (await session.get(ReferralWallet, owner)).balance
        assert (await report(session, 7, False, utcnow()))["period"] == {}


async def test_no_inviter_retains_full_amount(app):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    ident = await sale(sessions, settings, keys, owner, pack)
    await settle(sessions, settings, keys)
    async with sessions() as session:
        row = await session.get(ReferralSale, ident)
        assert row.inviter_id is None and row.commission_micro == 0
        event = await session.scalar(select(ReferralEntry).where(ReferralEntry.order_id == ident))
        assert event.metrics["gramly_micro"] == row.base_micro


async def test_bot_referral_screen_and_operator_authorization(app):
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    await tap(sessions, settings, keys, 301, "referrals")
    await tap(sessions, settings, keys, 301, "refadmin:list:0")
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.chat_id == 301).order_by(Outbox.id)))
        import json
        payloads = [json.loads(keys.decrypt(row.payload_ciphertext)).get("text", "") for row in rows]
        assert any("80%" in raw and "USDT" in raw for raw in payloads)
        assert any("Нет доступа" in raw for raw in payloads)


async def test_actual_admin_routes_auth_origin_and_action_idempotency(app):
    from gramly_partners.circles_admin import router
    sessions, settings, keys, owner, buyer, pack, _ = await funded(app)
    ident = await request(sessions, settings, keys, owner)
    app.include_router(router)
    root = "/api/admin/v1/partners/circles"
    headers = {"X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret,
        "X-Authentik-Username": "operator", "X-Authentik-Groups": "gramly-owners",
        "X-Gramly-Admin-Request": "1", "Origin": settings.admin_origin, "Idempotency-Key": uuid4().hex}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="https://partners.gramly.tech") as client:
        for path in ("/referrals", "/referrals/entries", "/referral-payouts", "/analytics/referrals"):
            assert (await client.get(root + path, headers=headers, params={"is_test": "true"})).status_code == 200
            assert (await client.get(root + path)).status_code == 403
        detail = await client.get(root + f"/referral-payouts/{ident}?is_test=true", headers=headers)
        assert detail.status_code == 200 and detail.json()["address"] == ADDRESS
        assert (await client.get(root + f"/referral-payouts/{ident}?is_test=false", headers=headers)).status_code == 404
        body = {"action": "take", "revision": 1, "is_test": True}
        url = root + f"/referral-payouts/{ident}/actions"
        bad = {**headers, "Origin": "https://wrong.example"}
        assert (await client.post(url, headers=bad, json=body)).status_code == 403
        first = await client.post(url, headers=headers, json=body)
        second = await client.post(url, headers=headers, json=body)
        assert first.status_code == second.status_code == 200 and first.json() == second.json()
        assert first.json()["status"] == "processing"


async def test_stale_rate_and_changed_wallet_preserve_balance(app):
    sessions, settings, keys, owner, buyer, pack, _ = await funded(app)
    async with sessions() as session, session.begin():
        row = await ref.wallet(session, owner)
        revision = row.revision
        (await session.get(ReferralRate, True)).source_at = utcnow() - timedelta(minutes=6)
    with pytest.raises(HTTPException, match="Курс"):
        await request(sessions, settings, keys, owner)
    async with sessions() as session, session.begin():
        (await session.get(ReferralRate, True)).source_at = utcnow()
        row = await ref.wallet(session, owner)
        row.revision += 1
    async with sessions() as session, session.begin():
        user = await session.get(Customer, owner)
        with pytest.raises(HTTPException, match="Баланс изменился"):
            await ref.request_payout(session, settings, keys, user, 20_000_000, ADDRESS, uuid4().hex, revision)
        assert (await session.get(ReferralWallet, owner)).reserved == 0


async def test_real_screen_and_operator_callback_pipeline(app):
    from types import SimpleNamespace

    from gramly_partners import circles_bot, worker
    sessions, settings, keys, owner, buyer, pack, _ = await funded(app)
    sequence = 1000
    calls = []
    async def call(token, method, payload, **kwargs):
        nonlocal sequence
        calls.append((method, payload))
        for buttons in payload.get("reply_markup", {}).get("inline_keyboard", []):
            for button in buttons:
                assert len(button.get("callback_data", "").encode()) <= 64
        if method == "sendMessage":
            sequence += 1
            return {"message_id": sequence}
        return True
    async def drain():
        while work := await worker.claim(sessions, Outbox, 90):
            await worker.process_outbox(sessions, settings, SimpleNamespace(call=call), keys, *work)
            async with sessions() as session, session.begin():
                await session.execute(update(Outbox).where(Outbox.sent_at.is_not(None))
                    .values(sent_at=utcnow() - timedelta(seconds=2)))
    async def click(actor, action, *, durable=False):
        async with sessions() as session, session.begin():
            user = await session.scalar(select(Customer).where(Customer.telegram_id == actor))
            state = user.screen
            data = "circles:" + action + ("" if durable else "~" + state["version"])
            message = {"chat": {"id": actor, "type": "private"}, "message_id": state["message_id"]}
            update = {"callback_query": {"id": uuid4().hex, "from": {"id": actor}, "data": data, "message": message}}
            await circles_bot.handle(session, settings, keys, SimpleNamespace(created_at=utcnow()), update)
        await drain()
    await drain()
    await click(301, "referrals")
    await click(301, "refwithdraw")
    await tap(sessions, settings, keys, 301, text="20")
    await drain()
    await tap(sessions, settings, keys, 301, text=ADDRESS)
    await drain()
    async with sessions() as session:
        draft = (await session.get(Customer, owner)).screen["referral_input"]
        token = draft["token"]
    await click(301, "refconfirm:" + token)
    async with sessions() as session:
        assert (await session.get(ReferralPayout, token)).status == "requested"
    await tap(sessions, settings, keys, 999)
    await drain()
    await click(999, f"refadmin:t:{token}:1", durable=True)
    async with sessions() as session:
        assert (await session.get(ReferralPayout, token)).status == "processing"
    await click(999, f"refadmin:p:{token}:2")
    await tap(sessions, settings, keys, 999, text="b" * 64 + " 1.5")
    await drain()
    await click(999, f"refadmin:c:{token}:2")
    async with sessions() as session:
        payout = await session.get(ReferralPayout, token)
        assert payout.status == "paid" and payout.network_fee_micro == 1_500_000
        assert (await session.get(ReferralWallet, owner)).reserved == 0
    assert any("Выплата подтверждена" in p.get("text", "") for _, p in calls)


async def test_paid_referral_notification_once_and_not_waiting_fx(app):
    import json
    sessions, settings, keys, owner, buyer, pack = await setup(app)
    async with sessions() as session, session.begin():
        (await session.get(Customer, owner)).opted_in = False
        rate = await session.get(ReferralRate, True)
        rate.source_at = utcnow() - timedelta(minutes=6)
    ident = await sale(sessions, settings, keys, buyer, pack)
    await settle(sessions, settings, keys)
    async def notices():
        async with sessions() as session:
            rows = list(await session.scalars(select(Outbox).where(Outbox.chat_id == 301)))
            return [p for r in rows if "Реферал оплатил покупку" in (p := json.loads(keys.decrypt(r.payload_ciphertext))).get("text", "")]
    assert await notices() == []
    async with sessions() as session, session.begin():
        (await session.get(ReferralRate, True)).source_at = utcnow()
        (await session.get(ReferralSale, ident)).due_at = utcnow()
    await asyncio.gather(settle(sessions, settings, keys), settle(sessions, settings, keys))
    await settle(sessions, settings, keys)
    items = await notices()
    assert len(items) == 1
    assert "80%" in items[0]["text"] and "USDT" in items[0]["text"] and "МСК" in items[0]["text"]
    assert "reader302" not in items[0]["text"] and "302" not in items[0]["text"]
    assert items[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "circles:referrals"
