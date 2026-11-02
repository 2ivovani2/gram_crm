from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select, text

from .auth import PERMISSIONS, AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .content_models import BundleAssignment, ContentCycle, ContentNotification
from .models import CatalogItem, ManagedBot, Owner, ProgramAssignment
from .services import check_revision, mutate
from .team_models import TeamMember

router = APIRouter(prefix="/api/admin/v1/partners", tags=["partners-team"])


class MemberEdit(BaseModel):
    sso_username: str | None = Field(default=None, max_length=200)
    permissions: list[str]
    active: bool = True
    revision: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=512)

    @field_validator("permissions")
    @classmethod
    def known_permissions(cls, value: list[str]) -> list[str]:
        if not set(value).issubset(PERMISSIONS):
            raise ValueError("Неизвестное разрешение")
        return sorted(set(value))


class FinanceEdit(BaseModel):
    stars_usd_rate: Decimal = Field(gt=0, max_digits=20, decimal_places=10)
    revision: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=512)


def member_json(row: TeamMember) -> dict:
    return {"telegram_id": row.telegram_id, "sso_username": row.sso_username,
            "permissions": sorted(row.permissions), "active": row.active,
            "revision": row.revision, "is_super_admin": False}


@router.get("/session")
async def identity(admin: AdminDep, settings: SettingsDep) -> dict:
    return {"username": admin.username, "telegram_id": admin.telegram_id,
            "permissions": sorted(admin.permissions), "is_super_admin": admin.is_super_admin,
            "owner_allowed": False, "ledger_mode": settings.default_ledger_mode}


@router.get("/members")
async def members(admin: AdminDep, session: SessionDep, settings: SettingsDep) -> dict:
    rows = list(await session.scalars(select(TeamMember).order_by(TeamMember.telegram_id)))
    items = [member_json(row) for row in rows if row.telegram_id != settings.super_admin_telegram_id]
    if settings.super_admin_telegram_id:
        items.insert(0, {"telegram_id": settings.super_admin_telegram_id,
                         "sso_username": settings.super_admin_sso_username or None,
                         "permissions": sorted(PERMISSIONS), "active": True,
                         "revision": 0, "is_super_admin": True})
    return {"items": items}


@router.put("/members/{telegram_id}")
async def member_edit(telegram_id: int, body: MemberEdit, request: Request,
                      admin: MutationAdminDep, session: SessionDep, settings: SettingsDep) -> dict:
    if telegram_id <= 0 or telegram_id >= 2**63:
        raise HTTPException(422, "Некорректный Telegram ID")
    if telegram_id == settings.super_admin_telegram_id:
        raise HTTPException(403, "Защищённого администратора нельзя изменить")
    username = (body.sso_username or "").strip() or None
    if username and (username == settings.super_admin_sso_username or any(ord(c) < 32 for c in username)):
        raise HTTPException(409, "Эту SSO-привязку использовать нельзя")
    async def operation() -> dict:
        # Serialize the small access registry, including unique SSO identity changes.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('partners:access',0))"))
        row = await session.get(TeamMember, telegram_id, with_for_update=True)
        if row:
            check_revision(row, body.revision)
        elif body.revision:
            raise HTTPException(409, "Сотрудник не найден. Обновите список")
        if username:
            occupied = await session.scalar(select(TeamMember.telegram_id).where(
                TeamMember.sso_username == username, TeamMember.telegram_id != telegram_id))
            if occupied:
                raise HTTPException(409, "SSO уже привязан к другому сотруднику")
        if row is None:
            row = TeamMember(telegram_id=telegram_id, revision=0)
            session.add(row)
        row.permissions, row.active, row.sso_username = body.permissions, body.active, username
        row.revision += 1
        await session.flush()
        return member_json(row)
    return await mutate(request, session, f"staff:{admin.telegram_id}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"member:{telegram_id}")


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
    return await mutate(request, session, f"staff:{admin.telegram_id}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource="finance-settings")


@router.get("/assignments")
async def assignments(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000),
                       bot_id: int | None = Query(None, ge=1)) -> dict:
    query = select(BundleAssignment, ProgramAssignment, ManagedBot, CatalogItem).join(
        ProgramAssignment, ProgramAssignment.id == BundleAssignment.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id)
    if bot_id:
        query = query.where(ManagedBot.id == bot_id)
    count = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(query.order_by(BundleAssignment.id.desc()).offset((page - 1) * 25).limit(25))).all()
    cycle_ids = [row.cycle_id for row, _, _, _ in rows]
    keys = dict((await session.execute(select(ContentCycle.id, ContentCycle.cycle_key)
                                       .where(ContentCycle.id.in_(cycle_ids)))).all())
    return {"items": [{"id": row.id, "instance_id": instance.id, "bot_id": bot.id, "bot_title": bot.title,
                       "bundle_id": item.id, "bundle_title": item.title, "cycle_key": keys[row.cycle_id],
                       "assigned_at": row.assigned_at.isoformat(),
                       "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None}
                      for row, instance, bot, item in rows], "total": count, "page": page, "page_size": 25}


@router.get("/cycles")
async def cycles(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000),
                  bot_id: int | None = Query(None, ge=1)) -> dict:
    query = select(ContentCycle, ProgramAssignment, ManagedBot.title).join(
        ProgramAssignment, ProgramAssignment.id == ContentCycle.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id)
    if bot_id:
        query = query.where(ProgramAssignment.bot_id == bot_id)
    count = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(query.order_by(ContentCycle.id.desc()).offset((page - 1) * 25).limit(25))).all()
    return {"items": [{"id": row.id, "instance_id": instance.id, "bot_id": instance.bot_id,
                       "bot_title": bot_title, "cycle_key": row.cycle_key, "target": row.target, "assigned": row.assigned,
                       "deficit": row.target - row.assigned if row.status == "pending" else 0,
                       "status": row.status} for row, instance, bot_title in rows],
            "total": count, "page": page, "page_size": 25}


@router.get("/notifications")
async def notifications(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    financial = ContentNotification.kind.startswith("financial_", autoescape=True)
    predicates = []
    if "content.view" in admin.permissions:
        predicates.append(~financial)
    if admin.permissions.intersection({"analytics.view", "payouts.manage"}):
        predicates.append(financial)
    where = or_(*predicates)
    rows = list(await session.scalars(select(ContentNotification).where(where).order_by(ContentNotification.id.desc())
                                      .offset((page - 1) * 25).limit(25)))
    return {"items": [{"id": row.id, "kind": row.kind, "created_at": row.created_at.isoformat(),
                       "message": row.message, "details": row.details} for row in rows],
            "total": await session.scalar(select(func.count(ContentNotification.id)).where(where)),
            "page": page, "page_size": 25}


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
    return await mutate(request, session, f"staff:{admin.telegram_id}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.action, resource=f"bot:{bot_id}")
