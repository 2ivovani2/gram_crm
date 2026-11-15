from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from .admin_filters import RecordFiltersDep
from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .content_models import BundleAssignment, ContentCycle, ContentNotification
from .models import CatalogItem, ManagedBot, Owner, ProgramAssignment
from .services import mutate

router = APIRouter(prefix="/api/admin/v1/partners", tags=["partners-team"])


class FinanceEdit(BaseModel):
    stars_usd_rate: Decimal = Field(gt=0, max_digits=20, decimal_places=10)
    revision: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=512)


@router.get("/session")
async def identity(admin: AdminDep, settings: SettingsDep) -> dict:
    return {"username": admin.username, "telegram_id": admin.telegram_id,
            "permissions": sorted(admin.permissions), "is_super_admin": admin.is_super_admin,
            "owner_allowed": False, "ledger_mode": settings.default_ledger_mode,
            "circles_enabled": settings.circles_enabled or settings.circles_admin_enabled}


@router.get("/settings")
async def finance_settings(admin: AdminDep, session: SessionDep, settings: SettingsDep) -> dict:
    from .payments import finance_settings_json
    return await finance_settings_json(session, settings)


@router.patch("/settings")
async def finance_edit(body: FinanceEdit, request: Request, admin: MutationAdminDep,
                       session: SessionDep, settings: SettingsDep) -> dict:
    async def operation() -> dict:
        from .payments import set_finance_settings
        await set_finance_settings(session, body.stars_usd_rate, body.revision)
        return await finance_settings(admin, session, settings)
    return await mutate(request, session, f"staff:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource="finance-settings")


@router.get("/assignments")
async def assignments(admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    query = select(BundleAssignment, ProgramAssignment, ManagedBot, CatalogItem).join(
        ProgramAssignment, ProgramAssignment.id == BundleAssignment.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id)
    query = query.where(*filters.conditions(BundleAssignment.id, ManagedBot.id, ManagedBot.title, CatalogItem.title,
                                             created_at=BundleAssignment.assigned_at))
    if filters.bot_id:
        query = query.where(ManagedBot.id == filters.bot_id)
    count = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(query.order_by(BundleAssignment.id.desc()).offset((filters.page - 1) * 25).limit(25))).all()
    cycle_ids = [row.cycle_id for row, _, _, _ in rows]
    keys = dict((await session.execute(select(ContentCycle.id, ContentCycle.cycle_key)
                                       .where(ContentCycle.id.in_(cycle_ids)))).all())
    return {"items": [{"id": row.id, "instance_id": instance.id, "bot_id": bot.id, "bot_title": bot.title,
                       "bundle_id": item.id, "bundle_title": item.title, "cycle_key": keys[row.cycle_id],
                       "assigned_at": row.assigned_at.isoformat(),
                       "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None}
                      for row, instance, bot, item in rows], "total": count, "page": filters.page, "page_size": 25}


@router.get("/cycles")
async def cycles(admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    query = select(ContentCycle, ProgramAssignment, ManagedBot.title).join(
        ProgramAssignment, ProgramAssignment.id == ContentCycle.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id)
    query = query.where(*filters.conditions(ContentCycle.id, ContentCycle.cycle_key, ManagedBot.title,
                                             created_at=ContentCycle.created_at, state=ContentCycle.status))
    if filters.bot_id:
        query = query.where(ProgramAssignment.bot_id == filters.bot_id)
    count = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(query.order_by(ContentCycle.id.desc()).offset((filters.page - 1) * 25).limit(25))).all()
    return {"items": [{"id": row.id, "instance_id": instance.id, "bot_id": instance.bot_id,
                       "bot_title": bot_title, "cycle_key": row.cycle_key, "target": row.target, "assigned": row.assigned,
                       "deficit": row.target - row.assigned if row.status == "pending" else 0,
                       "status": row.status} for row, instance, bot_title in rows],
            "total": count, "page": filters.page, "page_size": 25}


@router.get("/notifications")
async def notifications(admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    financial = ContentNotification.kind.startswith("financial_", autoescape=True)
    predicates = []
    if "content.view" in admin.permissions:
        predicates.append(~financial)
    if admin.permissions.intersection({"analytics.view", "payouts.manage"}):
        predicates.append(financial)
    where = or_(*predicates)
    conditions = [where, *filters.conditions(ContentNotification.id, ContentNotification.kind, ContentNotification.message,
                                             created_at=ContentNotification.created_at)]
    rows = list(await session.scalars(select(ContentNotification).where(*conditions).order_by(ContentNotification.id.desc())
                                      .offset((filters.page - 1) * 25).limit(25)))
    return {"items": [{"id": row.id, "kind": row.kind, "created_at": row.created_at.isoformat(),
                       "message": row.message, "details": row.details} for row in rows],
            "total": await session.scalar(select(func.count(ContentNotification.id)).where(*conditions)),
            "page": filters.page, "page_size": 25}


from .app_api import BotAction  # noqa: E402


@router.post("/bots/{bot_id}/actions")
async def bot_action(bot_id: int, body: BotAction, request: Request, admin: MutationAdminDep,
                     session: SessionDep, settings: SettingsDep) -> dict:
    from .app_api import apply_bot_action
    bot = await session.get(ManagedBot, bot_id)
    if not bot:
        raise HTTPException(404, "Бот не найден")
    owner = await session.get(Owner, bot.owner_id)
    async def operation() -> dict:
        return await apply_bot_action(session, settings, owner, bot_id, body)
    return await mutate(request, session, f"staff:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.action, resource=f"bot:{bot_id}")
