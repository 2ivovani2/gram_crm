"""Audited promotion controls; reports never trigger collection."""
from collections import Counter
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, or_, select, text

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .circles_campaign_models import CampaignTemplate
from .circles_models import Author, Clip
from .circles_promotion_models import Promotion, PromotionGift
from .circles_promotions import MESSAGE, TITLE, enabled, template_defaults
from .circles_text import Span, validate_text
from .maintenance import ReportSnapshot
from .models import AdminAudit, utcnow
from .services import mutate

router = APIRouter(prefix="/promotions", tags=["circles-promotions"])


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=1)


class PromotionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    notices_enabled: bool
    version: int = Field(ge=0)
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=1)
    templates: list[TemplateInput] = Field(min_length=4, max_length=4)


async def find(session, settings, realm, *, lock=False):
    query = select(Promotion).where(Promotion.interface_bot_id == settings.interface_bot_id, Promotion.is_test == realm)
    return await session.scalar(query.with_for_update() if lock else query)


async def view(session, row, settings):
    templates = list(await session.scalars(select(CampaignTemplate).where(
        CampaignTemplate.id.in_(row.template_ids)).order_by(CampaignTemplate.id))) if row else []
    return {"id": row.id if row else None, "enabled": bool(row and row.enabled),
        "notices_enabled": bool(row and row.notices_enabled), "version": row.version if row else 0,
        "title": row.title if row else TITLE, "message": row.message if row else MESSAGE,
        "rich_text": row.rich_text or {} if row else {}, "runtime_enabled": enabled(settings),
        "templates": [{"message": r.message, "rich_text": r.rich_text or {}} for r in templates] if templates else
            template_defaults()}


@router.get("")
async def config(admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False):
    return await view(session, await find(session, settings, is_test), settings)


@router.put("")
async def save(body: PromotionInput, request: Request, admin: MutationAdminDep, session: SessionDep,
               settings: SettingsDep, is_test: bool = False):
    from .circles_admin import verified_emojis
    if body.enabled and not enabled(settings):
        raise HTTPException(409, "Сначала выпустите и включите обработчик акции на обеих репликах")
    # Telegram verification must never keep a database transaction open.
    await session.commit()
    verified = [await verified_emojis(item, request) for item in (body, *body.templates)]
    try:
        rich = [validate_text(item.rich_text, {"message": item.message}, check) or None
                for item, check in zip((body, *body.templates), verified, strict=True)]
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    async def operation():
        # Serialize first creation as well as updates without blocking unrelated work.
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": settings.interface_bot_id * 2 + int(is_test)})
        row = await find(session, settings, is_test, lock=True)
        if (row.version if row else 0) != body.version:
            raise HTTPException(409, "Настройки уже изменились. Обновите данные, сохранив свой черновик")
        if row is None:
            row = Promotion(interface_bot_id=settings.interface_bot_id, is_test=is_test, version=0,
                            title=body.title, message=body.message, template_ids=[])
            session.add(row)
            await session.flush()
        row.version += 1
        row.title, row.message, row.rich_text = body.title, body.message, rich[0]
        row.enabled, row.notices_enabled = body.enabled, body.notices_enabled
        templates = list(await session.scalars(select(CampaignTemplate).where(
            CampaignTemplate.id.in_(row.template_ids)).order_by(CampaignTemplate.id)))
        if not templates:
            templates = [CampaignTemplate(kind="promotion", message=t.message, enabled=True) for t in body.templates]
            session.add_all(templates)
            await session.flush()
            row.template_ids = [t.id for t in templates]
        for index, template in enumerate(templates):
            template.message, template.rich_text = body.templates[index].message, rich[index+1]
        await session.flush()
        return await view(session, row, settings)
    return await mutate(request, session, f"circles-promotion:{settings.interface_bot_id}:{int(is_test)}",
                        body.model_dump(), operation, actor=admin.username,
                        resource=f"circles_promotion:{settings.interface_bot_id}:{int(is_test)}",
                        reason="Изменение настроек новогодней акции")


@router.get("/gifts")
async def gifts(admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False,
                page: Annotated[int, Query(ge=1, le=2000)] = 1):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    row = await find(session, settings, is_test)
    entries = list(await session.scalars(select(PromotionGift).where(PromotionGift.promotion_id == row.id)
        .order_by(PromotionGift.created_at.desc(), PromotionGift.order_id).offset((page-1)*30).limit(31))) if row else []
    return {"items": [{"order_id": g.order_id, "customer_id": g.customer_id, "status": g.status,
        "author_id": g.author_id, "title": g.purchase.get("title") if g.purchase else None,
        "created_at": g.created_at, "issued_at": g.issued_at} for g in entries[:30]],
        "page": page, "has_more": len(entries)>30}


@router.get("/catalogue")
async def catalogue(admin: AdminDep, session: SessionDep, page: Annotated[int, Query(ge=1,le=2000)] = 1):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    available=select(Clip.id).where(Clip.author_id==Author.id,Clip.published_at.is_not(None),
                                  Clip.archived_at.is_(None)).exists()
    rows=list(await session.scalars(select(Author).where(Author.published,Author.resale_allowed,
        Author.telegram_username.is_not(None),Author.telegram_username!="",
        or_(Author.rub_price_cents>0,Author.price_cents>0),available).order_by(Author.id.desc()).offset((page-1)*30).limit(31)))
    return {"items":[{"id":a.id,"name":a.name,"rub_price_cents":a.rub_price_cents,"price_cents":a.price_cents} for a in rows[:30]],
            "page":page,"has_more":len(rows)>30}


@router.get("/audit")
async def audit(admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False,
                before_id: Annotated[int | None, Query(gt=0,le=2**63-1)] = None):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    upper = before_id if before_id is not None else await session.scalar(select(func.max(AdminAudit.id))) or 0
    lower = max(0, upper-500)
    # Bound the primary-key range even when other products have a large audit history.
    rows = list(await session.scalars(select(AdminAudit).where(AdminAudit.id > lower, AdminAudit.id <= upper,
        AdminAudit.resource == f"circles_promotion:{settings.interface_bot_id}:{int(is_test)}")
        .order_by(AdminAudit.id.desc()).limit(31)))
    next_id = rows[29].id-1 if len(rows)>30 else lower
    return {"items":[{"id":r.id,"actor":r.actor,"at":r.created_at,"action":r.reason} for r in rows[:30]],
            "next_before":next_id or None}


@router.post("/gifts/{order_id}/retry")
async def retry(order_id: str, request: Request, admin: MutationAdminDep, session: SessionDep,
                settings: SettingsDep, is_test: bool = False):
    async def operation():
        gift = await session.get(PromotionGift, order_id, with_for_update=True)
        if not gift or gift.interface_bot_id != settings.interface_bot_id or gift.is_test != is_test:
            raise HTTPException(404, "Подарок не найден")
        if gift.status not in {"pending", "waiting"}:
            raise HTTPException(409, "Выданный подарок или возврат нельзя разыграть повторно")
        gift.due_at = utcnow()
        return {"status": gift.status}
    return await mutate(request, session, "circles-promotion-retry:"+order_id, {"is_test":is_test}, operation,
                        actor=admin.username, resource="circles_promotion_gift")


@router.get("/report")
async def report(admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False,
                 days: Annotated[int, Query(ge=7,le=90)] = 7):
    if days not in {7,30,90}:
        raise HTTPException(422, "Выберите 7, 30 или 90 дней")
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    row = await find(session, settings, is_test)
    snapshot = await session.get(ReportSnapshot, f"circles:promotion:{row.id}") if row else None
    from .circles_workspace import MOSCOW, read
    start=(utcnow().astimezone(MOSCOW).date()-timedelta(days=days-1)).isoformat()
    totals=Counter()
    if snapshot:
        for day, counters in snapshot.payload.get("daily",{}).items():
            if day >= start:
                totals.update(counters)
    business=await read(session,settings,is_test,str(days),group="kind")
    from .circles_engagement_analytics import report as notices_report
    notices=await notices_report(session,settings,"notifications",is_test,str(days))
    notices["items"]=[item for item in notices["items"] if item.get("kind") == "promotion"]
    notices.pop("summary",None)
    return {"source_at": snapshot.payload.get("source_at") if snapshot else None,
        "collected_at": snapshot.collected_at if snapshot else None,
        "stale": not snapshot or (utcnow()-snapshot.collected_at).total_seconds()>1200,
        "totals": dict(totals) if snapshot else None, "days": days,
        "complete": bool(snapshot and snapshot.payload.get("complete")), "notices": notices,
        "business": {k:business[k] for k in ("overview","payments","coverage","source_at","collected_at","stale")},
        "attribution": "Последний подтверждённый переход, оплата в течение 24 часов; связь, не причинный эффект"}
