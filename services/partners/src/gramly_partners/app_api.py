import json
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .auth import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    PrincipalDep,
    SessionDep,
    SettingsDep,
    create_session,
    digest,
    session_view,
)
from .crypto import TokenKeyring
from .models import (
    Faq,
    InboxEvent,
    ManagedBot,
    PayoutRequest,
    Program,
    ProgramAssignment,
    Sale,
    WebSession,
)
from .required_channel import GatedOwnerDep, api_membership
from .services import (
    bot_json,
    bots_json,
    check_revision,
    dashboard,
    mutate,
    owner_bot,
    payout_json,
    period_bounds,
    program_json,
    request_payout,
    sale_json,
)

router = APIRouter(prefix="/api/v1", tags=["partners-owner"])


class SessionInput(BaseModel):
    init_data: str = Field(min_length=1, max_length=16384)


class BotAction(BaseModel):
    action: Literal["pause", "resume", "switch", "detach"]
    revision: int = Field(ge=1)
    program_id: int | None = Field(default=None, ge=1)


class PayoutInput(BaseModel):
    amount_usd: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


@router.post("/session/telegram")
async def login(body: SessionInput, request: Request, response: Response,
                session: SessionDep, settings: SettingsDep) -> dict:
    from urllib.parse import urlsplit
    origin = urlsplit(settings.mini_app_url)
    if request.headers.get("origin") != f"{origin.scheme}://{origin.netloc}":
        raise HTTPException(403, "Недопустимый источник запроса")
    payload, token, csrf = await create_session(session, settings, body.init_data)
    response.set_cookie(SESSION_COOKIE, token, httponly=True, secure=settings.mini_app_cookie_secure,
                        samesite="strict", max_age=settings.mini_app_session_seconds, path="/")
    response.set_cookie(CSRF_COOKIE, csrf, httponly=False, secure=settings.mini_app_cookie_secure,
                        samesite="strict", max_age=settings.mini_app_session_seconds, path="/")
    response.headers["Cache-Control"] = "no-store"
    return payload


@router.get("/session")
async def get_session(request: Request, response: Response, owner: PrincipalDep,
                      session: SessionDep, settings: SettingsDep) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return await session_view(session, settings, owner, request.cookies.get(CSRF_COOKIE, ""))


@router.delete("/session")
async def logout(request: Request, response: Response, session: SessionDep, owner: PrincipalDep) -> dict:
    row = await session.get(WebSession, digest(request.cookies.get(SESSION_COOKIE, "")))
    if row:
        await session.delete(row)
        await session.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"ok": True}


@router.get("/required-channel")
async def required_channel(request: Request, owner: PrincipalDep, session: SessionDep, settings: SettingsDep) -> dict:
    await session.commit()
    return await api_membership(request, owner, settings)


@router.post("/required-channel/check")
async def required_channel_check(request: Request, owner: PrincipalDep, session: SessionDep, settings: SettingsDep) -> dict:
    await session.commit()
    return await api_membership(request, owner, settings, force=True)


@router.get("/programs")
async def programs(owner: GatedOwnerDep, session: SessionDep) -> dict:
    rows = (await session.scalars(select(Program).where(Program.is_available.is_(True)).order_by(Program.id))).all()
    return {"items": [program_json(row) for row in rows]}


@router.get("/bots")
async def bots(owner: GatedOwnerDep, session: SessionDep) -> dict:
    rows = (await session.scalars(select(ManagedBot).where(ManagedBot.owner_id == owner.id)
                                  .order_by(ManagedBot.id))).all()
    return {"items": await bots_json(session, list(rows))}


async def apply_bot_action(session, settings, owner, bot_id: int, body: BotAction) -> dict:
    from .content import record_state, release_instance
    bot = await owner_bot(session, owner.id, bot_id, lock=True)
    check_revision(bot, body.revision)
    if bot.status in {"detaching", "detached"}:
        raise HTTPException(409, "Бот отключается или уже отключён")
    if body.action == "pause":
        bot.status = "paused"
    elif body.action == "resume":
        if not bot.token_ciphertext:
            raise HTTPException(409, "Повторно подключите бота через owner-бота")
        bot.status = "connecting"
    elif body.action == "switch":
        program = await session.get(Program, body.program_id) if body.program_id else None
        if not program or not program.is_available or program.slug != "circles":
            raise HTTPException(409, "Выберите доступную программу")
        if program.id == bot.program_id:
            raise HTTPException(409, "Эта программа уже подключена")
        assignment = await session.scalar(select(ProgramAssignment).where(
            ProgramAssignment.bot_id == bot.id, ProgramAssignment.ended_at.is_(None)).with_for_update())
        if assignment:
            await release_instance(session, assignment.id)
            await session.flush()
        session.add(ProgramAssignment(bot_id=bot.id, program_id=program.id))
        bot.program_id = program.id
        bot.status = "connecting"
    else:
        bot.status = "detaching"
    bot.revision += 1
    await record_state(session, bot, bot.status)
    if body.action == "detach":
        assignment = await session.scalar(select(ProgramAssignment).where(
            ProgramAssignment.bot_id == bot.id, ProgramAssignment.ended_at.is_(None)))
        if assignment:
            await release_instance(session, assignment.id)
    if body.action != "pause":
        kind = "detach" if body.action == "detach" else "configure"
        cipher = TokenKeyring.parse(settings.token_encryption_keys).encrypt(json.dumps(
            {"kind": kind, "bot_id": bot.id, "revision": bot.revision}))
        session.add(InboxEvent(source_key=f"operation:{bot.id}", update_id=bot.revision,
                               actor_telegram_id=owner.telegram_id, bot_id=bot.id,
                               payload_ciphertext=cipher))
    await session.flush()
    return await bot_json(session, bot)


@router.post("/bots/{bot_id}/actions")
async def bot_action(bot_id: int, body: BotAction, request: Request, owner: GatedOwnerDep,
                     session: SessionDep, settings: SettingsDep) -> dict:
    async def operation() -> dict:
        return await apply_bot_action(session, settings, owner, bot_id, body)
    return await mutate(request, session, f"owner:{owner.id}", body.model_dump(mode="json"), operation)


@router.get("/dashboard")
async def get_dashboard(owner: GatedOwnerDep, session: SessionDep, bot_id: int | None = Query(None, ge=1),
                        date_from: date | None = None, date_to: date | None = None,
                        group: Literal["day", "week", "month", "quarter"] = "day",
                        mode: Literal["test", "live"] | None = None, settings: SettingsDep = None) -> dict:
    try:
        result = await dashboard(session, owner.id, bot_id, date_from, date_to, group,
                                 is_test=(mode or settings.default_ledger_mode) == "test")
    except HTTPException:
        await session.commit()
        raise
    await session.commit()
    return result


@router.get("/sales")
async def sales(owner: GatedOwnerDep, session: SessionDep, bot_id: int | None = Query(None, ge=1),
                date_from: date | None = None, date_to: date | None = None,
                page: int = Query(1, ge=1, le=100000), mode: Literal["test", "live"] | None = None,
                settings: SettingsDep = None) -> dict:
    if bot_id is not None:
        await owner_bot(session, owner.id, bot_id)
    _, _, start, end = period_bounds(date_from, date_to)
    predicates = [Sale.owner_id == owner.id, Sale.created_at >= start, Sale.created_at < end,
                  Sale.is_test.is_((mode or settings.default_ledger_mode) == "test")]
    if bot_id is not None:
        predicates.append(Sale.bot_id == bot_id)
    count = await session.scalar(select(func.count(Sale.id)).where(*predicates))
    rows = (await session.execute(select(Sale, ManagedBot).join(ManagedBot, ManagedBot.id == Sale.bot_id)
                                  .where(*predicates).order_by(Sale.created_at.desc(), Sale.id.desc())
                                  .offset((page - 1) * 25).limit(25))).all()
    return {"items": [sale_json(sale, bot) for sale, bot in rows], "total": count, "page": page, "page_size": 25}


@router.get("/payouts")
async def payouts(owner: GatedOwnerDep, session: SessionDep, page: int = Query(1, ge=1, le=100000),
                  mode: Literal["test", "live"] | None = None, settings: SettingsDep = None) -> dict:
    predicates = [PayoutRequest.owner_id == owner.id,
                  PayoutRequest.is_test.is_((mode or settings.default_ledger_mode) == "test")]
    count = await session.scalar(select(func.count(PayoutRequest.id)).where(*predicates))
    rows = (await session.scalars(select(PayoutRequest).where(*predicates)
                                  .order_by(PayoutRequest.id.desc()).offset((page - 1) * 25).limit(25))).all()
    return {"items": [payout_json(row) for row in rows], "total": count, "page": page, "page_size": 25}


@router.post("/payouts")
async def payout(body: PayoutInput, request: Request, owner: GatedOwnerDep, session: SessionDep,
                 settings: SettingsDep, mode: Literal["test", "live"] | None = None) -> dict:
    async def operation() -> dict:
        return await request_payout(session, owner.id, body.amount_usd,
                                    is_test=(mode or settings.default_ledger_mode) == "test")
    return await mutate(request, session, f"owner:{owner.id}",
                        {**body.model_dump(mode="json"), "mode": mode or settings.default_ledger_mode}, operation)


@router.get("/faq")
async def faq(owner: GatedOwnerDep, session: SessionDep) -> dict:
    rows = (await session.scalars(select(Faq).order_by(Faq.id))).all()
    return {"items": [{"id": row.id, "question": row.question, "answer": row.answer,
                       "revision": row.revision} for row in rows]}
