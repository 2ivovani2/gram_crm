from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    FeatureFlag,
    Owner,
    OwnerNotification,
    Payment,
    Plan,
    PrivateSubscription,
    Subscription,
    WalletRenewal,
)


def business_access_condition(owner_id: Any, now: datetime) -> Any:
    """The same owner is Business once, regardless of the number of paid products."""
    return or_(
        exists(select(Subscription.id).join(Plan, Plan.id == Subscription.plan_id).where(
            Subscription.owner_id == owner_id, Plan.slug == "business", Plan.is_active.is_(True),
            Subscription.status == "active", Subscription.starts_at <= now,
            or_(Subscription.ends_at.is_(None), Subscription.ends_at > now),
        )),
        exists(select(PrivateSubscription.owner_id).where(
            PrivateSubscription.owner_id == owner_id, PrivateSubscription.starts_at <= now,
            PrivateSubscription.ends_at > now,
            exists(select(Plan.id).where(Plan.slug == "business", Plan.is_active.is_(True))),
        )),
    )


async def private_manager(session: AsyncSession) -> int | None:
    flag = await session.get(FeatureFlag, "private_weekly_checkout")
    if flag is None or not flag.enabled:
        return None
    manager_id = flag.config.get("manager_owner_id")
    if not isinstance(manager_id, int):
        return None
    manager = await session.get(Owner, manager_id)
    return manager.id if manager is not None else None


def private_payload(row: PrivateSubscription | None, *, now: datetime | None = None) -> dict[str, object] | None:
    if row is None:
        return None
    now = now or datetime.now(UTC)
    state = "active" if row.ends_at > now else "past_due"
    if not row.renewal_enabled:
        state = "canceled" if row.ends_at > now else "expired"
    return {"status": state, "starts_at": row.starts_at.isoformat(), "ends_at": row.ends_at.isoformat(),
            "renewal_enabled": row.renewal_enabled, "revision": row.revision,
            "payment_check_pending": row.payment_check_pending, "price_usd": "15.00"}


async def queue_notice(session: AsyncSession, *, owner_id: int, key: str,
                       title: str, body: str, button_text: str = "", button_url: str = "", subject_owner_id: int | None = None,
                       ui: dict[str, Any] | None = None) -> None:
    await session.execute(insert(OwnerNotification).values(
        owner_id=owner_id, kind="subscription_change", dedupe_key=key, sequence=0,
        payload={"title": title, "body": body, "button_text": button_text, "button_url": button_url, "subject_owner_id": subject_owner_id,
                 "ui": {"quote_body": True, **(ui or {})}},
        status="pending", attempts=0, due_at=datetime.now(UTC),
    ).on_conflict_do_nothing(constraint="uq_owner_notification_dedupe"))


async def private_notices(session: AsyncSession, row: PrivateSubscription, event: str,
                          key: str, *, payment_id: int | None = None) -> None:
    owner = await session.get(Owner, row.owner_id)
    assert owner is not None
    from zoneinfo import ZoneInfo
    until = row.ends_at.astimezone(ZoneInfo("Europe/Minsk")).strftime("%d.%m.%Y %H:%M")
    name = " ".join(filter(None, (owner.first_name, owner.last_name))) or "Клиент"
    contact = f"@{owner.username}" if owner.username else f"tg://user?id={owner.telegram_id}"
    customer = {
        "paid": "Business+ оплачен. Все возможности Business доступны на 7 дней. Менеджер настроит приветственного бота и приветственную цепочку — вам не нужно заниматься настройками. Напишите @gramlymanager — менеджер также сможет связаться с вами.",
        "reminder": "Завтра заканчивается оплаченная неделя Business+. Оплатите следующие 7 дней в разделе «Подписка».",
        "unpaid": "Продление Business+ не оплачено. Для продолжения оплатите $15 за 7 дней в разделе «Подписка».",
        "canceled": "Продление Business+ отменено. Оплаченный доступ сохранится до конца срока.",
        "resumed": "Напоминания о продлении Business+ включены. Продление оплачивается вручную.",
    }[event]
    renewal = await session.get(WalletRenewal, (row.owner_id, "private_weekly"))
    if event == "resumed" and renewal is not None:
        customer = "Автопродление Business+ с баланса USDT включено. При нехватке средств повторы идут раз в час до исходной границы 72 часа."
    from .config import get_settings
    bot_name = get_settings().interface_bot_username
    reminder_url = f"https://t.me/{bot_name}?start=private" if bot_name else get_settings().mini_app_url
    payment = await session.get(Payment, payment_id) if payment_id else None
    if event != "paid" or payment is None or payment.provider != "wallet":
        receipt = f"payment:{payment_id}" if event == "paid" and payment_id else None
        body = f"{customer}\nОплачено до {until} (Минск)."
        if receipt:
            body += f"\nСтоимость: 15.00 USD. Оплата №{payment_id}.\nПродление: вручную."
        await queue_notice(session, owner_id=row.owner_id, key=key+":client", title="Business+", subject_owner_id=row.owner_id,
                           body=body,
                           button_text="Оплатить неделю" if event in {"reminder", "unpaid"} else "Написать менеджеру",
                           button_url=reminder_url if event in {"reminder", "unpaid"} else "https://t.me/gramlymanager",
                           ui={"receipt_key": receipt, "event": event, "emoji_key": "success" if receipt else "subscription"})
    if event == "reminder":
        return
    manager = {"paid": "Клиент оплатил Business+. Свяжитесь с ним и настройте приветственного бота и приветственную цепочку.",
               "unpaid": "Клиент не оплатил продление Business+.",
               "canceled": "Клиент отменил продление Business+.",
               "resumed": "Клиент возобновил напоминания о продлении Business+."}[event]
    await queue_notice(session, owner_id=row.manager_owner_id, key=key+":manager", title="Business+ · клиент", subject_owner_id=row.owner_id,
                       body=f"{manager}\n{name} · {contact}\nОплачено до {until} (Минск)."
                            + (f"\nОплата №{payment_id}: $15." if payment_id else ""),
                       button_text="Связаться с клиентом", button_url=f"tg://user?id={owner.telegram_id}")


async def grant_private(session: AsyncSession, payment: Payment, paid_at: datetime) -> None:
    manager_id = int(payment.purchase_snapshot["manager_owner_id"])
    row = await session.get(PrivateSubscription, payment.owner_id, with_for_update=True, populate_existing=True)
    if row is None:
        row = PrivateSubscription(owner_id=payment.owner_id, manager_owner_id=manager_id,
                                  last_payment_id=payment.id, starts_at=paid_at,
                                  ends_at=paid_at + timedelta(days=7), renewal_enabled=True, revision=1)
        session.add(row)
    else:
        row.ends_at = max(row.ends_at, paid_at) + timedelta(days=7)
        row.last_payment_id = payment.id
        row.revision += 1
        # Paying an already issued invoice never silently reverses cancellation.
    row.notice_due_at = row.ends_at - timedelta(days=1) if row.renewal_enabled else None
    row.reminder_sent_at = None
    row.expiry_notified_at = None
    row.payment_check_pending = False
    row.lease_owner = None
    row.lease_expires_at = None
    await session.flush()
    await private_notices(session, row, "paid", f"private-paid:{payment.id}", payment_id=payment.id)


async def set_private_renewal(session: AsyncSession, owner_id: int, enabled: bool, *, source: str | None = None) -> dict[str, object]:
    renewal = await session.get(WalletRenewal, (owner_id, "private_weekly"))
    if renewal is not None:
        from .wallet import toggle_renewal
        await toggle_renewal(session, owner_id, "private_weekly", enabled,
                            source or f"private:{owner_id}:{uuid.uuid4().hex}", commit=False)
        await session.flush()
        return private_payload(await session.get(PrivateSubscription, owner_id)) or {}
    await session.execute(select(Owner.id).where(Owner.id == owner_id).with_for_update())
    row = await session.get(PrivateSubscription, owner_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise ValueError("Недельная подписка не найдена")
    if row.renewal_enabled != enabled:
        row.renewal_enabled = enabled
        row.revision += 1
        row.notice_due_at = max(datetime.now(UTC), row.ends_at - timedelta(days=1)) if enabled else None
        row.lease_owner = None
        row.lease_expires_at = None
        await private_notices(session, row, "resumed" if enabled else "canceled",
                              f"private-renewal:{owner_id}:{row.revision}")
    await session.flush()
    return private_payload(row) or {}


async def claim_private_notice(session: AsyncSession, worker_id: str) -> PrivateSubscription | None:
    now = datetime.now(UTC)
    row = await session.scalar(select(PrivateSubscription).where(
        PrivateSubscription.renewal_enabled.is_(True), PrivateSubscription.notice_due_at <= now,
        or_(PrivateSubscription.lease_expires_at.is_(None), PrivateSubscription.lease_expires_at < now),
    ).order_by(PrivateSubscription.notice_due_at).with_for_update(skip_locked=True).limit(1))
    if row is None:
        return None
    row.lease_owner = worker_id
    row.lease_expires_at = now + timedelta(seconds=60)
    await session.commit()
    return row


async def finish_private_notice(session: AsyncSession, claimed: PrivateSubscription, worker_id: str,
                                *, provider_available: bool) -> None:
    now = datetime.now(UTC)
    row = await session.get(PrivateSubscription, claimed.owner_id, with_for_update=True, populate_existing=True)
    if row is None or row.revision != claimed.revision or row.lease_owner != worker_id:
        return
    if not provider_available:
        row.payment_check_pending = True
        row.notice_due_at = now + timedelta(minutes=5)
    elif row.ends_at > now:
        row.payment_check_pending = False
        if row.reminder_sent_at is None:
            await private_notices(session, row, "reminder", f"private-reminder:{row.owner_id}:{row.ends_at.isoformat()}")
            row.reminder_sent_at = now
        row.notice_due_at = row.ends_at
    else:
        row.payment_check_pending = False
        if row.expiry_notified_at is None:
            await private_notices(session, row, "unpaid", f"private-unpaid:{row.owner_id}:{row.ends_at.isoformat()}")
            row.expiry_notified_at = now
        row.notice_due_at = None
    row.lease_owner = None
    row.lease_expires_at = None
    await session.commit()
