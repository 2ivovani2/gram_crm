"""Hello-admin storefront catalogue, customers and reconciliation reports."""
from datetime import datetime
from json import dumps
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep, require_permission
from .circles_models import (
    Author,
    Category,
    Clip,
    ClipAccess,
    Customer,
    NoticeConfig,
    Order,
    Pack,
    Task,
    TaskChannel,
    TaskChannelClaim,
    TaskClaim,
)
from .circles_promotion_admin import router as promotion_router
from .circles_text import Span, validate_text
from .circles_ui import EMOJI, markup
from .circles_workspace_api import router as workspace_router
from .crypto import TokenKeyring
from .models import IdempotencyRecord, Media, Outbox, PayoutRequest, utcnow
from .payment_models import PaymentOrder
from .services import mutate
from .telegram import Telegram, TelegramError

router = APIRouter(prefix="/api/admin/v1/partners/circles", tags=["circles-admin"])
router.include_router(promotion_router)
PAGE = 30
Page = Annotated[int, Query(ge=1, le=2000)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Kind = Literal["views", "reveals"]
TABLES = {"authors": Author, "clips": Clip, "packs": Pack, "tasks": Task}


class AuthorInput(BaseModel):
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=3)
    stars_price: int | None = Field(default=None, strict=True, gt=0, le=1_000_000)
    rub_price_cents: int | None = Field(default=None, strict=True, gt=0, le=100_000_000)
    name: Title
    gender: str = Field(pattern=r"^[a-z0-9_]{1,8}$")
    teaser: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    profile: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    published: bool = False
    telegram_username: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
    photo_id: str | None = Field(default=None, min_length=1, max_length=36)
    price_cents: int | None = Field(default=None, gt=0, le=100_000_000)
    resale_allowed: bool = False


class ClipInput(BaseModel):
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=3)
    stars_price: int | None = Field(default=None, strict=True, gt=0, le=1_000_000)
    rub_price_cents: int | None = Field(default=None, strict=True, gt=0, le=100_000_000)
    title: Title
    author_id: int = Field(gt=0)
    media_id: str = Field(min_length=1, max_length=36)
    sort_order: int = Field(default=0, ge=0, le=1_000_000)
    status: Literal["draft", "published", "archived"] = "draft"
    price_cents: int | None = Field(default=None, gt=0, le=100_000_000)


class PackInput(BaseModel):
    stars_price: int | None = Field(default=None, strict=True, gt=0, le=1_000_000)
    rub_price_cents: int | None = Field(default=None, strict=True, gt=0, le=100_000_000)
    kind: Kind
    units: int = Field(gt=0, le=1_000_000)
    price_cents: int | None = Field(default=None, gt=0, le=100_000_000)
    published: bool = False


class TaskInput(BaseModel):
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=3)
    title: Title
    kind: Literal["clips", "streak", "invite", "channel"]
    target: int = Field(default=1, gt=0, le=10_000)
    reward_kind: Kind = "views"
    reward: int | None = Field(default=None, gt=0, le=10_000)
    published: bool = False
    channel_url: str | None = Field(default=None, max_length=512)
    channel_id: int | None = Field(default=None, strict=True, lt=0, gt=-(2**63))
    is_test: bool = False

    @model_validator(mode="after")
    def channel_task(self):
        if self.kind == "channel":
            from .circles_tasks import channel_reference
            channel_reference(self.channel_url, self.channel_id)
            if self.target != 1 or self.reward_kind != "views" or not self.reward:
                raise ValueError("Укажите награду просмотрами за одну подписку")
        return self


class TaskChannelInput(BaseModel):
    channel_url: str = Field(min_length=1, max_length=512)
    channel_id: int | None = Field(default=None, strict=True, lt=0, gt=-(2**63))
    is_test: bool = False


def mapping(row, keys):
    return {key: getattr(row, key) for key in keys.split()}


def serialize(resource, row):
    if resource == "clips":
        return {**mapping(row, "id title author_id media_id sort_order published_at archived_at price_cents stars_price rub_price_cents rich_text"),
                "status": "archived" if row.archived_at else "published" if row.published_at else "draft",
                "preview_url": f"/api/admin/v1/partners/media/{row.media_id}"}
    if resource == "authors":
        return {**mapping(row, "id name gender teaser profile published telegram_username resale_allowed photo_id price_cents stars_price rub_price_cents rich_text"),
                "photo_url": f"/api/admin/v1/partners/media/{row.photo_id}" if row.photo_id else None}
    return mapping(row, {
        "packs": "id kind units price_cents stars_price rub_price_cents published",
        "tasks": "id title kind target reward_kind reward published rich_text is_test channel_id channel_url channel_bot_id channel_check_status channel_checked_at revision first_published_at",
    }[resource])


def list_result(items, page, convert):
    return {"items": [convert(row) for row in items[:PAGE]], "page": page, "has_more": len(items) > PAGE}


async def page_rows(session, query, page):
    return list(await session.scalars(query.offset((page - 1) * PAGE).limit(PAGE + 1)))


class ReferralPayoutAction(BaseModel):
    action: Literal["take", "paid", "reject", "review", "release"]
    revision: int = Field(gt=0)
    is_test: bool
    reason: str = Field(default="", max_length=512)
    tx_hash: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    network_fee: str = Field(default="0", max_length=32)
    no_transfer_confirmed: bool = False


def referral_payout_json(row, keys=None):
    from .circles_referrals import money
    value = {**mapping(row, "id customer_id is_test status revision tx_hash reason actor created_at updated_at"),
        "amount": money(row.amount_micro), "network_fee": money(row.network_fee_micro), "network": "TRC20"}
    if keys is not None:
        value["address"] = keys.decrypt(row.address_ciphertext)
    return jsonable_encoder(value)


@router.get("/referrals")
async def referrals(request: Request, admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False, page: Page = 1, ranking: bool = False):
    if ranking:
        from .circles_workspace_api import parameters
        from .circles_workspace_api import ranking as read_ranking
        return await read_ranking(session, settings, is_test, parameters(request))
    from .circles_referral_models import ReferralSale, ReferralWallet
    from .circles_referrals import wallet_json
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    waiting = select(ReferralSale.order_id).where(ReferralSale.inviter_id == Customer.id,
        ReferralSale.stage == "valuation").exists()
    rows = (await session.execute(select(Customer, ReferralWallet, waiting).join(ReferralWallet,
        ReferralWallet.customer_id == Customer.id).where(Customer.is_test == is_test)
        .order_by(Customer.id.desc()).offset((page - 1) * PAGE).limit(PAGE + 1))).all()
    return {"items": [{"id": u.id, "username": u.username, "valuation_pending": pending, **wallet_json(w)} for u, w, pending in rows[:PAGE]],
        "page": page, "has_more": len(rows) > PAGE}


@router.get("/referrals/entries")
async def referral_entries(admin: AdminDep, session: SessionDep, is_test: bool = False, page: Page = 1,
                           customer_id: Annotated[int | None, Query(gt=0)] = None):
    from .circles_referral_models import ReferralEntry
    from .circles_referrals import money
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    query = select(ReferralEntry).where(ReferralEntry.is_test == is_test)
    if customer_id:
        query = query.where(ReferralEntry.customer_id == customer_id)
    rows = await page_rows(session, query.order_by(ReferralEntry.id.desc()), page)
    return list_result(rows, page, lambda r: {**mapping(r, "id customer_id kind order_id payout_id actor at"),
        "pending": money(r.pending_delta), "balance": money(r.balance_delta),
        "reserved": money(r.reserved_delta), "paid": money(r.paid_delta)})


@router.get("/referral-payouts")
async def referral_payouts(admin: AdminDep, session: SessionDep, is_test: bool = False, page: Page = 1,
                          status: Literal["all", "requested", "processing", "review", "paid", "rejected", "cancelled"] = "all"):
    from .circles_referral_models import ReferralPayout
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    query = select(ReferralPayout).where(ReferralPayout.is_test == is_test)
    if status != "all":
        query = query.where(ReferralPayout.status == status)
    return list_result(await page_rows(session, query.order_by(ReferralPayout.created_at.desc(), ReferralPayout.id), page),
        page, referral_payout_json)


@router.get("/referral-payouts/{ident}")
async def referral_payout_detail(ident: str, admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False):
    from .circles_referral_models import ReferralPayout
    require_permission(admin, "payouts.manage")
    row = await session.get(ReferralPayout, ident)
    if not row or row.is_test != is_test:
        raise HTTPException(404, "Заявка не найдена")
    return referral_payout_json(row, TokenKeyring.parse(settings.token_encryption_keys))


@router.post("/referral-payouts/{ident}/actions")
async def referral_payout_action(ident: str, body: ReferralPayoutAction, request: Request,
                                admin: MutationAdminDep, session: SessionDep, settings: SettingsDep):
    from .circles_referral_models import ReferralPayout
    from .circles_referrals import micro, payout_action
    require_permission(admin, "payouts.manage")
    async def operation():
        row = await session.get(ReferralPayout, ident)
        if not row or row.is_test != body.is_test:
            raise HTTPException(404, "Заявка не найдена")
        if body.action == "release" and not body.no_transfer_confirmed:
            raise HTTPException(422, "Для снятия резерва подтвердите, что внешний перевод не выполнен")
        value = await payout_action(session, settings, TokenKeyring.parse(settings.token_encryption_keys), ident,
            body.action, body.revision, actor="sso:" + admin.username, reason=body.reason,
            tx_hash=body.tx_hash, fee_micro=micro(body.network_fee, zero=True))
        return referral_payout_json(value)
    try:
        return await mutate(request, session, "circles:referral-payout:" + ident, body.model_dump(), operation,
            actor=admin.username, resource="circles_referral_payout:" + ident, reason=body.reason or "Ручная выплата USDT")
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Финансовые данные изменились или транзакция уже использована. Откройте заявку заново") from None


from .circles_engagement_analytics import router as engagement_router  # noqa: E402

router.include_router(engagement_router)


@router.get("/analytics/{section}")
async def analytics(section: Literal["overview", "activation", "content", "quality", "referrals", "workspace"], request: Request, admin: AdminDep,
                    session: SessionDep, settings: SettingsDep, days: Literal["7", "30", "90"] = "7", is_test: bool = False):
    if section == "workspace":
        from .circles_workspace_api import parameters, report
        return await report(session, settings, is_test, parameters(request))
    from .circles_analytics import snapshot
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    return await snapshot(session, section, int(days), is_test)


@router.get("/customers")
async def customers(request: Request, admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False, page: Page = 1,
                    q: Annotated[str, Query(max_length=64)] = "", workspace: bool = False):
    if workspace:
        from .circles_workspace_api import customers as read_customers
        from .circles_workspace_api import parameters
        return await read_customers(session, settings, is_test, parameters(request))
    query = select(Customer).where(Customer.is_test == is_test)
    q = q.strip().removeprefix("@")
    if q:
        filters = [Customer.username.icontains(q, autoescape=True), Customer.name.icontains(q, autoescape=True)]
        if q.isascii() and q.isdecimal() and len(q) <= 18:
            filters.append(Customer.telegram_id == int(q))
        query = query.where(or_(*filters))
    rows = await page_rows(session, query.order_by(Customer.id.desc()), page)
    return list_result(rows, page, lambda row: mapping(
        row, "id telegram_id name username views reveals trial_remaining last_activity_at opted_in delivery_blocked"))


class ViewGrantInput(BaseModel):
    is_test: bool
    pack_id: int | None = Field(default=None, strict=True, gt=0)
    units: int | None = Field(default=None, strict=True, gt=0, le=1_000_000)
    expected_units: int | None = Field(default=None, strict=True, gt=0, le=1_000_000)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=256)]

    @model_validator(mode="after")
    def one_source(self):
        if (self.pack_id is None) == (self.units is None):
            raise ValueError("Выберите пакет или укажите количество просмотров")
        if (self.pack_id is not None) != (self.expected_units is not None):
            raise ValueError("Подтвердите количество просмотров выбранного пакета")
        return self


@router.post("/customers/{customer_id}/grants")
async def grant_views(customer_id: int, body: ViewGrantInput, request: Request, admin: MutationAdminDep,
                      session: SessionDep, settings: SettingsDep):
    if (not settings.circles_enabled or body.is_test != (settings.payment_environment == "test")
            or body.is_test != settings.telegram_test_environment):
        raise HTTPException(409, "Выдача доступна только в активном окружении бота")
    realm = "test" if body.is_test else "live"

    async def operation():
        from .circles_random import return_buttons
        user = await session.get(Customer, customer_id, with_for_update=True)
        if not user or user.is_test != body.is_test:
            raise HTTPException(404, "Пользователь не найден")
        units = body.units
        if body.pack_id is not None:
            pack = await session.get(Pack, body.pack_id, with_for_update=True)
            if not pack or not pack.published or pack.kind != "views":
                raise HTTPException(409, "Пакет просмотров больше недоступен")
            if pack.units != body.expected_units:
                raise HTTPException(409, "Пакет изменился. Проверьте новое количество перед выдачей")
            units = pack.units
        if user.views > 2**63 - 1 - units:
            raise HTTPException(409, "Баланс просмотров превышает допустимый предел")
        user.views += units
        notification = None
        from .interface_transport import activated
        if not user.delivery_blocked or not activated(settings, user):
            keys = TokenKeyring.parse(settings.token_encryption_keys)
            notification = Outbox(bot_id=None, chat_id=user.telegram_id, method="sendMessage",
                payload_ciphertext=keys.encrypt(dumps({"chat_id": user.telegram_id,
                    "text": f"Вам начислено {units} просмотров.\nДоступно просмотров: {user.views}.",
                    "reply_markup": markup([*return_buttons(user, settings), [("Смотреть кружки", "notice:next", "watch", "success")],
                                            [("Мой баланс", "notice:profile", "profile", None)]])})))
            notification.interface_bot_id = settings.interface_bot_id
            if not activated(settings, user):
                notification.status = "waiting_start"
            session.add(notification)
        await session.flush()
        return {"id": str(uuid4()), "units": units, "pack_id": body.pack_id, "balance": user.views,
                "actor": admin.username, "reason": body.reason, "source": "manual_sbp",
                "created_at": utcnow().isoformat(), "notification_id": notification.id if notification else None,
                "notification_status": "pending" if notification else "blocked"}

    return await mutate(request, session, f"circles:grant:{realm}:{customer_id}", body.model_dump(), operation,
                        actor=admin.username, resource=f"circles_customer:{realm}:{customer_id}",
                        reason=f"Выдача просмотров: units={body.units}, pack={body.pack_id}; {body.reason}")


@router.get("/customers/{customer_id}/grants")
async def view_grants(customer_id: int, admin: AdminDep, session: SessionDep, is_test: bool = False, page: Page = 1):
    user = await session.get(Customer, customer_id)
    if not user or user.is_test != is_test:
        raise HTTPException(404, "Пользователь не найден")
    scope = f"circles:grant:{'test' if is_test else 'live'}:{customer_id}"
    rows = await page_rows(session, select(IdempotencyRecord).where(IdempotencyRecord.scope == scope)
                           .order_by(IdempotencyRecord.created_at.desc(), IdempotencyRecord.key), page)
    ids = [row.response["notification_id"] for row in rows[:PAGE] if row.response.get("notification_id")]
    states = dict((await session.execute(select(Outbox.id, Outbox.status).where(Outbox.id.in_(ids)))).all()) if ids else {}
    return list_result(rows, page, lambda row: {**row.response,
        "notification_status": states.get(row.response.get("notification_id"), row.response["notification_status"])})


@router.get("/customers/{customer_id}")
async def customer_detail(customer_id: int, admin: AdminDep, session: SessionDep, page: Page = 1,
                          is_test: bool = False, history: Literal["views", "purchases", "reactions"] = "views"):
    user = await session.get(Customer, customer_id)
    if not user or user.is_test != is_test:
        raise HTTPException(404, "Пользователь не найден")
    if history == "purchases":
        query = select(Order).where(Order.customer_id == user.id).order_by(Order.created_at.desc(), Order.id)
        return list_result(await page_rows(session, query, page), page, order_json)
    query = (select(ClipAccess, Clip.title).join(Clip, Clip.id == ClipAccess.clip_id)
             .where(ClipAccess.customer_id == user.id, ClipAccess.reaction != 0 if history == "reactions" else ClipAccess.access_kind == "permanent").order_by(ClipAccess.accessed_at.desc(), ClipAccess.clip_id)
             .offset((page - 1) * PAGE).limit(PAGE + 1))
    rows = (await session.execute(query)).all()
    return list_result(rows, page, lambda row: {"clip_id": row[0].clip_id, "title": row[1],
                                               "accessed_at": row[0].accessed_at, "reaction": row[0].reaction})


def order_json(row):
    result = mapping(row, "id customer_id kind units price_cents stars_amount gateway_amount gateway_currency gateway_method provider status created_at paid_at cancelled_at last_error_code purchase target_id")
    result["financial_status"] = row.status
    if row.cancelled_at and row.status not in {"paid", "refunded"}:
        result["status"] = "cancelled"
    return result


@router.get("/purchases")
async def purchases(request: Request, admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False, page: Page = 1, workspace: bool = False):
    if workspace:
        from .circles_workspace_api import parameters
        from .circles_workspace_api import purchases as read_purchases
        return await read_purchases(session, settings, is_test, parameters(request))
    from .maintenance import ReportSnapshot
    # Lists read authoritative rows; totals come only from the bounded background collector.
    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
    cached = await session.get(ReportSnapshot, f"circles:purchase:summary:{int(is_test)}")
    summary = dict(cached.payload) if cached and cached.payload else {
        "paid": None, "revenue_usd": None, "revenue_stars": None, "review": None, "popular": [], "summary_state": "unknown"}
    summary["collected_at"] = cached.collected_at.isoformat() if cached and cached.collected_at else None
    summary["stale"] = bool(cached and cached.collected_at and (utcnow() - cached.collected_at).total_seconds() > 1200)
    rows = await page_rows(session, select(Order).where(Order.is_test == is_test)
                           .order_by(Order.created_at.desc(), Order.id), page)
    return {**list_result(rows, page, order_json), **summary}


@router.get("/legacy")
async def legacy(admin: AdminDep, session: SessionDep, page: Page = 1, is_test: bool = False,
                 kind: Literal["orders", "payouts", "grants"] = "orders"):
    from .buyer_models import BuyerGrant

    model, fields = {
        "orders": (PaymentOrder, "id status buyer_telegram_id price_cents created_at"),
        "payouts": (PayoutRequest, "id status amount_cents created_at"),
        "grants": (BuyerGrant, "id buyer_telegram_id bot_id bundle_id revoked_at created_at"),
    }[kind]
    rows = await page_rows(session, select(model).where(model.is_test == is_test).order_by(model.id.desc()), page)
    return list_result(rows, page, lambda row: mapping(row, fields))


class NoticeInput(BaseModel):
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=3)
    enabled: bool
    interval_hours: Literal[3, 4]
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class CategoryInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


@router.get("/categories")
async def categories(admin: AdminDep, session: SessionDep):
    rows = await session.scalars(select(Category).order_by(Category.sort_order, Category.id))
    return {"items": [{"id": row.id, "name": row.name} for row in rows]}


@router.post("/categories")
async def add_category(body: CategoryInput, request: Request, admin: MutationAdminDep, session: SessionDep):
    async def operation():
        # Serializing category creation also bounds the Telegram filter keyboard.
        await session.execute(text("SELECT pg_advisory_xact_lock(18271541)"))
        if await session.scalar(select(Category.id).where(func.lower(Category.name) == body.name.lower())):
            raise HTTPException(409, "Категория с таким названием уже существует")
        if await session.scalar(select(func.count()).select_from(Category)) >= 50:
            raise HTTPException(422, "Допустимо до 50 категорий")
        row = Category(id=uuid4().hex[:8], name=body.name)
        session.add(row)
        await session.flush()
        return {"id": row.id, "name": row.name}

    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(), operation,
                        actor=admin.username, resource="circles_category")


@router.get("/emoji")
async def emoji_catalog(admin: AdminDep):
    return [{"role": role, "id": identifier, "fallback": fallback}
            for role, (identifier, fallback) in EMOJI.items()]


async def verified_emojis(body, request):
    identifiers = {span.custom_emoji_id for spans in body.rich_text.values() for span in spans
                   if span.type == "custom_emoji" and span.custom_emoji_id}
    identifiers -= {identifier for identifier, _ in EMOJI.values()}
    if not identifiers:
        return {}
    if len(identifiers) > 100:
        raise HTTPException(422, "В одной записи допустимо до 100 разных эмодзи")
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            stickers = await Telegram(client).call(request.app.state.settings.interface_bot_token,
                "getCustomEmojiStickers", {"custom_emoji_ids": sorted(identifiers)})
    except TelegramError:
        raise HTTPException(502, "Не удалось проверить эмодзи в Telegram. Повторите сохранение") from None
    return {item["custom_emoji_id"]: item.get("emoji") or "⭐" for item in stickers
            if item.get("custom_emoji_id") in identifiers}


def rich_text_values(body, row, fields, values, verified=None):
    if "rich_text" in body.model_fields_set:
        try:
            return validate_text(body.rich_text, {name: values[name] for name in fields}, verified) or None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    previous = getattr(row, "rich_text", None) or {}
    return {name: previous[name] for name in fields
            if name in previous and values[name] == getattr(row, name)} or None


@router.get("/notifications")
async def notifications(admin: AdminDep, session: SessionDep):
    row = await session.get(NoticeConfig, 1)
    return mapping(row, "enabled interval_hours message rich_text") if row else {
        "enabled": False, "interval_hours": 4, "message": "В «Кружочках» тебя ждут анкеты и видео 👀",
    }


@router.put("/notifications")
async def save_notifications(body: NoticeInput, request: Request, admin: MutationAdminDep, session: SessionDep):
    values = body.model_dump()
    verified = await verified_emojis(body, request)

    async def operation():
        row = await session.get(NoticeConfig, 1, with_for_update=True)
        values["rich_text"] = rich_text_values(body, row, ("message",), values, verified)
        await session.execute(insert(NoticeConfig).values(id=1, **values).on_conflict_do_update(
            index_elements=[NoticeConfig.id], set_=values))
        return values

    return await mutate(request, session, f"admin:{admin.username}", values, operation,
                        actor=admin.username, resource="circles_notifications")


async def probe_task_channel(request, body):
    from .circles_tasks import inspect_channel
    settings = request.app.state.settings
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            return await inspect_channel(Telegram(client, settings.telegram_api_base_url,
                test_environment=settings.telegram_test_environment), settings, body.channel_url, body.channel_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/tasks/check-channel")
async def check_task_channel(body: TaskChannelInput, request: Request, admin: MutationAdminDep, session: SessionDep):
    from .circles_tasks import remember_channel
    await session.commit()
    result = await probe_task_channel(request, body)
    written = await remember_channel(session, request.app.state.settings, result, body.is_test)
    if result.get("channel_id") and written:
        await session.execute(update(Task).where(Task.kind == "channel", Task.channel_id == result["channel_id"],
            Task.is_test == body.is_test, Task.channel_bot_id == request.app.state.settings.interface_bot_id).values(
                channel_check_status=result["channel_check_status"],
                channel_checked_at=datetime.fromisoformat(result["channel_checked_at"])))
    elif result.get("channel_id"):
        latest = await session.get(TaskChannel, (request.app.state.settings.interface_bot_id,
            body.is_test, result["channel_id"]))
        if latest:
            result.update(channel_check_status="ready" if latest.admin_ready else "not_admin",
                          channel_checked_at=latest.checked_at.isoformat())
    await session.commit()
    return result


@router.get("/task-channels")
async def task_channels(request: Request, admin: AdminDep, session: SessionDep, is_test: bool = False):
    rows = list(await session.scalars(select(TaskChannel).where(
        TaskChannel.interface_bot_id == request.app.state.settings.interface_bot_id,
        TaskChannel.is_test == is_test).order_by(TaskChannel.checked_at.desc(), TaskChannel.channel_id).limit(101)))
    return {"items": [mapping(row, "channel_id title username admin_ready checked_at") for row in rows[:100]],
            "has_more": len(rows) > 100}


@router.get("/tasks/{task_id}/claims")
async def task_claims(task_id: int, admin: AdminDep, session: SessionDep, page: Page = 1, is_test: bool = False):
    rows = (await session.execute(select(TaskChannelClaim, Customer).join(Customer,
        Customer.id == TaskChannelClaim.customer_id).where(TaskChannelClaim.task_id == task_id,
        Customer.is_test == is_test).order_by(TaskChannelClaim.claimed_at.desc(), TaskChannelClaim.customer_id)
        .offset((page - 1) * PAGE).limit(PAGE + 1))).all()
    return list_result(rows, page, lambda pair: {
        **mapping(pair[0], "customer_id claimed_at reward"), **mapping(pair[1], "name telegram_id")})


@router.get("/tasks/{task_id}")
async def task_detail(task_id: int, admin: AdminDep, session: SessionDep, is_test: bool = False):
    task = await session.get(Task, task_id)
    if not task or task.kind != "channel" or task.is_test != is_test:
        raise HTTPException(404, "Задание не найдено")
    return serialize("tasks", task)


@router.get("/{resource}")
async def catalogue(resource: Literal["authors", "clips", "packs", "tasks"], admin: AdminDep,
                    session: SessionDep, page: Page = 1,
                    q: Annotated[str, Query(max_length=64)] = "", author_id: int | None = None,
                    status: Literal["draft", "published", "archived"] | None = None,
                    processing: Literal["processed", "legacy"] | None = None,
                    sort: Literal["newest", "oldest"] = "newest", is_test: bool | None = None,
                    kind: Literal["channel"] | None = None):
    model = TABLES[resource]
    query = select(model)
    if resource == "tasks":
        if kind == "channel":
            query = query.where(Task.kind == "channel")
        if is_test is not None:
            query = query.where(Task.is_test == is_test)
    if resource == "authors" and q.strip():
        query = query.where(Author.name.icontains(q.strip(), autoescape=True))
    if resource == "clips":
        query = (select(Clip, Author.name, Media)
                 .select_from(Clip)
                 .join(Author, Author.id == Clip.author_id)
                 .join(Media, Media.id == Clip.media_id))
        if author_id:
            query = query.where(Clip.author_id == author_id)
        if q.strip():
            query = query.where(Author.name.icontains(q.strip(), autoescape=True))
        if status:
            query = query.where({
                "draft": (Clip.published_at.is_(None) & Clip.archived_at.is_(None)),
                "published": (Clip.published_at.is_not(None) & Clip.archived_at.is_(None)),
                "archived": Clip.archived_at.is_not(None),
            }[status])
        if processing:
            query = query.where(Media.duration_seconds.is_not(None) if processing == "processed"
                                else Media.duration_seconds.is_(None))
        order = (Media.created_at.asc(), Clip.id.asc()) if sort == "oldest" else (
            Media.created_at.desc(), Clip.id.desc())
        rows = (await session.execute(query.order_by(*order).offset((page - 1) * PAGE).limit(PAGE + 1))).all()
        return list_result(rows, page, lambda row: {
            **serialize(resource, row[0]), "author_name": row[1],
            **mapping(row[2], "created_at size_bytes duration_seconds was_trimmed"),
        })
    rows = await page_rows(session, query.order_by(model.id.desc()), page)
    result = list_result(rows, page, lambda row: serialize(resource, row))
    if resource == "tasks" and result["items"]:
        claims = TaskChannelClaim if kind == "channel" else TaskClaim
        counts = dict((await session.execute(select(claims.task_id, func.count())
            .where(claims.task_id.in_([item["id"] for item in result["items"]]))
            .group_by(claims.task_id))).all())
        for item in result["items"]:
            item["completed"] = counts.get(item["id"], 0)
    return result


async def save(request, admin, session, resource, item_id, body):
    verified = await verified_emojis(body, request) if hasattr(body, "rich_text") else {}
    channel = None
    if resource == "tasks" and body.kind == "channel":
        await session.commit()
        channel = await probe_task_channel(request, body)
        if not channel.get("channel_id"):
            raise HTTPException(422, "Не удалось определить канал. Проверьте ссылку и права бота")
        if body.published and channel["channel_check_status"] != "ready":
            raise HTTPException(422, {"message": "Бот должен быть администратором канала. Добавьте его и повторите проверку", **channel})

    async def operation():
        model = TABLES[resource]
        row = None if item_id is None else await session.get(model, item_id, with_for_update=True)
        if item_id is not None and row is None:
            raise HTTPException(404, "Запись не найдена")
        previously_published = bool(row and resource == "clips" and row.published_at)
        values = body.model_dump()
        if channel is not None:
            from .circles_tasks import remember_channel
            if row and row.channel_id != channel["channel_id"]:
                raise HTTPException(409, "Канал задания менять нельзя. Создайте новое задание")
            if row and (row.kind != "channel" or row.is_test != body.is_test):
                raise HTTPException(409, "Тип и окружение задания менять нельзя")
            written = await remember_channel(session, request.app.state.settings, channel, body.is_test)
            if not written:
                latest = await session.get(TaskChannel, (request.app.state.settings.interface_bot_id,
                    body.is_test, channel["channel_id"]))
                if latest:
                    channel["channel_check_status"] = "ready" if latest.admin_ready else "not_admin"
                    channel["channel_checked_at"] = latest.checked_at.isoformat()
                if body.published and channel["channel_check_status"] != "ready":
                    raise HTTPException(422, "Права бота изменились. Проверьте канал повторно")
            values.update({key: value for key, value in channel.items() if key != "username"})
            values["channel_checked_at"] = datetime.fromisoformat(channel["channel_checked_at"])
            values["revision"] = row.revision + 1 if row else 1
        elif resource == "tasks" and row and row.kind == "channel":
            raise HTTPException(409, "Тип задания менять нельзя")
        if resource == "authors" and await session.get(Category, body.gender) is None:
            raise HTTPException(422, "Выберите существующую категорию")
        text_fields = {"authors": ("name", "teaser", "profile"), "clips": ("title",), "tasks": ("title",)}
        if resource in text_fields:
            values["rich_text"] = rich_text_values(body, row, text_fields[resource], values, verified)
        if resource in {"authors", "clips", "packs"}:
            prices = {"price_cents", "stars_price", "rub_price_cents"}
            for optional in (prices | {"photo_id", "telegram_username", "resale_allowed"}) - body.model_fields_set:
                values.pop(optional, None)
            if any(key in values and values[key] != getattr(row, key, None) for key in prices):
                require_permission(admin, "pricing.manage")
        if resource == "authors":
            picture_id = values.get("photo_id", row.photo_id if row else None)
            price = any(values.get(key, getattr(row, key, None)) for key in ("price_cents", "stars_price", "rub_price_cents"))
            consent = values.get("resale_allowed", row.resale_allowed if row else False)
            contact = values.get("telegram_username", row.telegram_username if row else None)
            if picture_id:
                picture = await session.get(Media, picture_id)
                if not picture or picture.content_type not in {"image/jpeg", "image/png"}:
                    raise HTTPException(422, "Выберите загруженную фотографию")
            if values["published"] and (picture_id or price) and not consent:
                raise HTTPException(422, "Подтвердите разрешение автора")
            if values["published"] and price and not contact:
                raise HTTPException(422, "Для продажи укажите @username автора")
        if resource == "packs":
            if body.published and not any(values.get(key, getattr(row, key, None))
                                          for key in ("price_cents", "stars_price", "rub_price_cents")):
                raise HTTPException(422, "Укажите цену")
            if row and (body.kind, body.units) != (row.kind, row.units):
                raise HTTPException(409, "Для другого состава создайте новый пакет")
        if resource == "tasks" and body.published and not body.reward:
            raise HTTPException(422, "Укажите награду")
        if resource == "clips":
            if item_id is None:
                from .media_framing import check_cancelled
                await check_cancelled(session, admin.username, request.headers.get("Idempotency-Key", ""))
            author = await session.get(Author, body.author_id)
            media = await session.get(Media, body.media_id)
            if not author or not media or media.content_type != "video/mp4":
                raise HTTPException(422, "Выберите автора и загруженный файл")
            if row and body.author_id != row.author_id:
                raise HTTPException(409, "Для другого автора создайте новую запись")
            if row and row.published_at and body.media_id != row.media_id:
                raise HTTPException(409, "Для замены опубликованного видео создайте новый кружок")
            if body.status == "published" and not author.published:
                raise HTTPException(422, "Сначала опубликуйте анкету автора")
            if row and row.published_at and body.status == "draft":
                raise HTTPException(409, "Опубликованный кружок можно архивировать")
            values.pop("status")
            values.update(published_at=(row.published_at if row else None) or
                          (utcnow() if body.status == "published" else None),
                          archived_at=utcnow() if body.status == "archived" else None)
        if not row:
            row = model(**values)
            session.add(row)
        else:
            for key, value in values.items():
                setattr(row, key, value)
        try:
            await session.flush()
        except IntegrityError:
            raise HTTPException(409, "Такая запись уже существует") from None
        if resource == "clips" and row.published_at and not previously_published:
            from .circles_campaigns import record_publication
            await record_publication(session, request.app.state.settings, "clip", row.id)
        if resource == "tasks" and row.kind == "channel" and row.published and row.first_published_at is None:
            row.first_published_at = utcnow()
            from .circles_campaigns import record_publication
            await record_publication(session, request.app.state.settings, "task", row.id)
        result = serialize(resource, row)
        return {key: value.isoformat() if key.endswith("_at") and value else value for key, value in result.items()}

    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(), operation,
                        actor=admin.username, reason="Управление магазином «Кружочки»", resource=resource)


@router.post("/authors")
@router.put("/authors/{item_id}")
async def save_author(body: AuthorInput, request: Request, admin: MutationAdminDep, session: SessionDep,
                      item_id: int | None = None):
    return await save(request, admin, session, "authors", item_id, body)


@router.post("/clips")
@router.put("/clips/{item_id}")
async def save_clip(body: ClipInput, request: Request, admin: MutationAdminDep, session: SessionDep,
                    item_id: int | None = None):
    return await save(request, admin, session, "clips", item_id, body)


@router.post("/packs")
@router.put("/packs/{item_id}")
async def save_pack(body: PackInput, request: Request, admin: MutationAdminDep, session: SessionDep,
                    item_id: int | None = None):
    return await save(request, admin, session, "packs", item_id, body)


@router.post("/tasks")
@router.put("/tasks/{item_id}")
async def save_task(body: TaskInput, request: Request, admin: MutationAdminDep, session: SessionDep,
                    item_id: int | None = None):
    return await save(request, admin, session, "tasks", item_id, body)


from .circles_campaign_admin import router as campaign_router  # noqa: E402

router.include_router(campaign_router)
router.include_router(workspace_router)
