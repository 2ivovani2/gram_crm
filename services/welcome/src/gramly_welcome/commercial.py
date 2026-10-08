from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import FeatureFlag, ManagedBot, Owner, Plan, Subscription


class BotLimitError(ValueError):
    pass


@dataclass(frozen=True)
class AccessSnapshot:
    entitled: bool
    status: str
    plan_slug: str | None
    plan_name: str | None
    ends_at: datetime | None
    entitlements: dict[str, bool]
    max_bots: int
    max_channels: int
    monthly_delivery_operations: int
    media_storage_bytes: int


def no_access(status: str = "none") -> AccessSnapshot:
    return AccessSnapshot(False, status, None, None, None, {}, 0, 0, 0, 0)


async def access_for_owner(
    session: AsyncSession, owner_id: int, *, now: datetime | None = None
) -> AccessSnapshot:
    current = now or datetime.now(UTC)
    from .models import PrivateSubscription
    private = await session.get(PrivateSubscription, owner_id)
    private_active = private is not None and private.starts_at <= current < private.ends_at
    row = (
        await session.execute(
            select(Subscription, Plan)
            .join(Plan, Plan.id == Subscription.plan_id)
            .where(Subscription.owner_id == owner_id)
        )
    ).one_or_none()
    if row is not None:
        subscription, plan = row
        entitled = (
            subscription.status == "active"
            and subscription.starts_at <= current
            and (subscription.ends_at is None or current < subscription.ends_at)
            and plan.is_active
        )
        if entitled and plan.slug == "business":
            ends_at = subscription.ends_at
            if private_active and private is not None and ends_at is not None:
                ends_at = max(ends_at, private.ends_at)
            return _access_snapshot(plan, status=subscription.status, ends_at=ends_at)
        if entitled and not private_active:
            return _access_snapshot(plan, status=subscription.status, ends_at=subscription.ends_at)
    if private_active and private is not None:
        business = await session.scalar(select(Plan).where(Plan.slug == "business", Plan.is_active.is_(True)))
        if business is not None:
            return _access_snapshot(business, status="active", ends_at=private.ends_at)
    free = await session.scalar(select(Plan).where(Plan.slug == "free", Plan.is_active.is_(True)))
    if free is None:
        return no_access("configuration_error")
    return _access_snapshot(free, status="free", ends_at=None)


def _access_snapshot(plan: Plan, *, status: str, ends_at: datetime | None) -> AccessSnapshot:
    return AccessSnapshot(
        entitled=True,
        status=status,
        plan_slug=plan.slug,
        plan_name=plan.display_name,
        ends_at=ends_at,
        entitlements={key: bool(value) for key, value in plan.entitlements.items()},
        max_bots=plan.max_bots,
        max_channels=plan.max_channels,
        monthly_delivery_operations=plan.monthly_delivery_operations,
        media_storage_bytes=plan.media_storage_bytes,
    )


async def ensure_free_access(
    session: AsyncSession, owner_id: int, *, now: datetime | None = None
) -> AccessSnapshot:
    current = now or datetime.now(UTC)
    existing = await session.scalar(
        select(Subscription).where(Subscription.owner_id == owner_id).with_for_update()
    )
    if existing is not None:
        existing_plan = await session.get(Plan, existing.plan_id)
        if (
            existing_plan is not None
            and existing_plan.slug == "business"
            and existing.status == "active"
            and existing.ends_at is not None
        ):
            # Access already falls back to Free after ends_at. Preserve the paid
            # period so billing can atomically record expiry and its notification.
            return await access_for_owner(session, owner_id, now=current)

    free_plan = await session.scalar(select(Plan).where(Plan.slug == "free", Plan.is_active.is_(True)))
    if free_plan is None:
        raise RuntimeError("Free plan is not configured")
    await session.execute(
        insert(Subscription)
        .values(
            owner_id=owner_id,
            plan_id=free_plan.id,
            source="free",
            status="active",
            starts_at=current,
            ends_at=None,
            auto_renew=False,
        )
        .on_conflict_do_update(
            constraint="subscription_owner_id_key",
            set_={
                "plan_id": free_plan.id,
                "source": "free",
                "status": "active",
                "starts_at": current,
                "ends_at": None,
                "auto_renew": False,
                "external_reference": "",
                "updated_at": current,
            },
        )
    )
    await session.commit()
    return await access_for_owner(session, owner_id, now=current)


async def lock_bot_admission(
    session: AsyncSession, owner_id: int, *, now: datetime | None = None,
) -> AccessSnapshot:
    # Held through insertion/transfer commit, shared with native owner actions.
    # NO KEY UPDATE permits the FK checks of concurrent durable webhook writes.
    owner = await session.scalar(select(Owner.id).where(Owner.id == owner_id)
                                 .with_for_update(key_share=True))
    if owner is None:
        raise BotLimitError("Owner not found")
    access = await access_for_owner(session, owner_id, now=now)
    count = int(await session.scalar(select(func.count(ManagedBot.id))
                                    .where(ManagedBot.owner_id == owner_id)) or 0)
    if not access.entitled or count >= access.max_bots:
        raise BotLimitError("Owner has reached the bot limit")
    return access


async def feature_flag_enabled(session: AsyncSession, key: str) -> bool:
    value = await session.scalar(select(FeatureFlag.enabled).where(FeatureFlag.key == key))
    return bool(value)


def payment_method_ready(plan: Plan, method: str) -> bool:
    if method == "crypto_pay":
        return bool(plan.crypto_pay_enabled and plan.price_rub is not None and plan.price_rub > 0)
    if method == "telegram_stars":
        return bool(
            plan.stars_enabled
            and plan.price_xtr is not None
            and plan.price_xtr > 0
            and plan.referral_base_rub is not None
            and plan.referral_base_rub > Decimal("0")
        )
    raise ValueError("Unknown payment method")


def public_plan_payload(plan: Plan) -> dict[str, Any]:
    from .billing_offers import BUSINESS_DISCOUNTS, business_quote
    return {
        "offers": [{key: value for key, value in business_quote(plan, months).items() if key != "referral_base_rub"} for months in BUSINESS_DISCOUNTS] if plan.slug == "business" else [],
        "slug": plan.slug,
        "name": plan.display_name,
        "entitlements": plan.entitlements,
        "quotas": {
            "bots": plan.max_bots,
            "channels": plan.max_channels,
            "monthly_delivery_operations": plan.monthly_delivery_operations,
            "media_storage_bytes": plan.media_storage_bytes,
        },
        "prices": {
            "rub": str(plan.price_rub) if payment_method_ready(plan, "crypto_pay") else None,
            "xtr": plan.price_xtr if payment_method_ready(plan, "telegram_stars") else None,
        },
    }


async def list_sellable_plans(session: AsyncSession) -> list[dict[str, Any]]:
    plans = list(
        (
            await session.scalars(
                select(Plan).where(Plan.is_active.is_(True), Plan.is_sellable.is_(True)).order_by(Plan.id)
            )
        ).all()
    )
    return [public_plan_payload(plan) for plan in plans]
