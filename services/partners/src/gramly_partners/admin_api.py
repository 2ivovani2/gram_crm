from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .auth import AdminDep, MutationAdminDep, SessionDep
from .models import CatalogItem, Faq, InboxEvent, ManagedBot, Media, Owner, PayoutRequest, Program, Sale
from .services import (
    bot_json,
    check_revision,
    create_mock_sale,
    mutate,
    payout_json,
    program_json,
    sale_json,
    settle_payout,
    usd,
)

router = APIRouter(prefix="/api/admin/v1/partners", tags=["partners-admin"])


class PayoutAction(BaseModel):
    action: Literal["approve", "reject"]
    reason: str = Field(min_length=3, max_length=512)


class ProgramEdit(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=8192)
    instructions: str | None = Field(default=None, max_length=8192)
    is_available: bool | None = None
    owner_share_bps: int | None = Field(default=None, ge=0, le=10000)
    revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=512)


class FaqInput(BaseModel):
    question: str = Field(min_length=1, max_length=512)
    answer: str = Field(min_length=1, max_length=16000)


class FaqEdit(FaqInput):
    revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=512)


class CatalogInput(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    media_id: str = Field(min_length=36, max_length=36)
    sort_order: int = Field(default=0, ge=0, le=1000000)


class CatalogEdit(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=256)
    state: Literal["draft", "published", "archived"] | None = None
    sort_order: int | None = Field(default=None, ge=0, le=1000000)
    revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=512)


class MockSaleInput(BaseModel):
    bot_id: int = Field(ge=1)
    buyer_telegram_id: int = Field(gt=0)
    buyer_username: str = Field(default="", max_length=64)
    gross_usd: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    gateway_fee_usd: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    started_at: datetime | None = None
    paid_at: datetime | None = None


def catalog_json(row: CatalogItem) -> dict:
    return {"id": row.id, "title": row.title, "media_id": row.media_id,
            "preview_url": f"/api/admin/v1/partners/media/{row.media_id}", "state": row.state,
            "sort_order": row.sort_order, "revision": row.revision}


def faq_json(row: Faq) -> dict:
    return {"id": row.id, "question": row.question, "answer": row.answer, "revision": row.revision}


@router.get("/summary")
async def summary(admin: AdminDep, session: SessionDep) -> dict:
    sale = (await session.execute(select(func.count(Sale.id), func.coalesce(func.sum(Sale.gross_cents), 0),
                                        func.coalesce(func.sum(Sale.owner_cents), 0),
                                        func.coalesce(func.sum(Sale.platform_cents), 0))
                                 .where(Sale.is_test.is_(True), Sale.status == "confirmed"))).one()
    return {"is_test": True, "owners_count": await session.scalar(select(func.count(Owner.id))),
            "bots_count": await session.scalar(select(func.count(ManagedBot.id))),
            "active_bots_count": await session.scalar(select(func.count(ManagedBot.id))
                                                       .where(ManagedBot.status == "active")),
            "sales_count": sale[0], "sales_usd": usd(sale[1]), "owner_income_usd": usd(sale[2]),
            "platform_income_usd": usd(sale[3]),
            "pending_payouts": await session.scalar(select(func.count(PayoutRequest.id))
                                                     .where(PayoutRequest.status.in_(["requested", "processing"]))),
            "queue_depth": await session.scalar(select(func.count(InboxEvent.id))
                                                  .where(InboxEvent.status.in_(["pending", "processing"])))}


@router.get("/owners")
async def owners(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    rows = (await session.execute(select(Owner, func.count(ManagedBot.id)).outerjoin(
        ManagedBot, ManagedBot.owner_id == Owner.id).group_by(Owner.id).order_by(Owner.id)
        .offset((page - 1) * 25).limit(25))).all()
    return {"items": [{"id": row.id, "telegram_id": row.telegram_id, "first_name": row.first_name,
                        "username": row.username, "bots_count": count} for row, count in rows],
            "total": await session.scalar(select(func.count(Owner.id))), "page": page, "page_size": 25}


@router.get("/bots")
async def bots(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    rows = (await session.scalars(select(ManagedBot).order_by(ManagedBot.id)
                                  .offset((page - 1) * 25).limit(25))).all()
    return {"items": [await bot_json(session, row) for row in rows],
            "total": await session.scalar(select(func.count(ManagedBot.id))), "page": page, "page_size": 25}


@router.get("/sales")
async def sales(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    rows = (await session.execute(select(Sale, ManagedBot).join(ManagedBot, ManagedBot.id == Sale.bot_id)
                                  .order_by(Sale.id.desc()).offset((page - 1) * 25).limit(25))).all()
    return {"items": [sale_json(sale, bot) for sale, bot in rows],
            "total": await session.scalar(select(func.count(Sale.id))), "page": page, "page_size": 25}


@router.get("/payouts")
async def payouts(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    rows = (await session.scalars(select(PayoutRequest).order_by(PayoutRequest.id.desc())
                                  .offset((page - 1) * 25).limit(25))).all()
    return {"items": [payout_json(row) for row in rows],
            "total": await session.scalar(select(func.count(PayoutRequest.id))), "page": page, "page_size": 25}


@router.post("/payouts/{payout_id}/actions")
async def payout_action(payout_id: int, body: PayoutAction, request: Request,
                        admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        return await settle_payout(session, payout_id, body.action == "approve")
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"payout:{payout_id}")


@router.get("/programs")
async def programs(admin: AdminDep, session: SessionDep) -> dict:
    return {"items": [program_json(row) for row in (await session.scalars(select(Program).order_by(Program.id))).all()]}


@router.patch("/programs/{program_id}")
async def program_edit(program_id: int, body: ProgramEdit, request: Request,
                        admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        row = await session.scalar(select(Program).where(Program.id == program_id).with_for_update())
        if not row:
            raise HTTPException(404, "Программа не найдена")
        check_revision(row, body.revision)
        for name, value in body.model_dump(exclude_unset=True, exclude={"revision", "reason"}).items():
            if value is not None:
                setattr(row, name, value)
        row.revision += 1
        return program_json(row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"program:{program_id}")


@router.get("/faq")
async def faq(admin: AdminDep, session: SessionDep) -> dict:
    return {"items": [faq_json(row) for row in (await session.scalars(select(Faq).order_by(Faq.id))).all()]}


@router.post("/faq")
async def faq_create(body: FaqInput, request: Request, admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        row = Faq(**body.model_dump())
        session.add(row)
        await session.flush()
        return faq_json(row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, resource="faq")


@router.patch("/faq/{faq_id}")
async def faq_edit(faq_id: int, body: FaqEdit, request: Request, admin: MutationAdminDep,
                    session: SessionDep) -> dict:
    async def operation() -> dict:
        row = await session.scalar(select(Faq).where(Faq.id == faq_id).with_for_update())
        if not row:
            raise HTTPException(404, "Вопрос не найден")
        check_revision(row, body.revision)
        row.question, row.answer = body.question, body.answer
        row.revision += 1
        return faq_json(row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"faq:{faq_id}")


@router.get("/catalog")
async def catalog(admin: AdminDep, session: SessionDep, page: int = Query(1, ge=1, le=100000)) -> dict:
    rows = (await session.scalars(select(CatalogItem).order_by(CatalogItem.sort_order, CatalogItem.id)
                                  .offset((page - 1) * 25).limit(25))).all()
    return {"items": [catalog_json(row) for row in rows], "page": page, "page_size": 25,
            "total": await session.scalar(select(func.count(CatalogItem.id)))}


@router.post("/catalog")
async def catalog_create(body: CatalogInput, request: Request, admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        media = await session.get(Media, body.media_id)
        if not media:
            raise HTTPException(404, "Файл не найден")
        program = await session.scalar(select(Program).where(Program.slug == "circles"))
        if not program:
            raise HTTPException(409, "Программа «Кружки» ещё не настроена")
        row = CatalogItem(**body.model_dump(), program_id=program.id)
        session.add(row)
        await session.flush()
        return catalog_json(row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, resource="catalog")


@router.patch("/catalog/{item_id}")
async def catalog_edit(item_id: int, body: CatalogEdit, request: Request,
                        admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        row = await session.scalar(select(CatalogItem).where(CatalogItem.id == item_id).with_for_update())
        if not row:
            raise HTTPException(404, "Материал не найден")
        check_revision(row, body.revision)
        for name, value in body.model_dump(exclude_unset=True, exclude={"revision", "reason"}).items():
            if value is not None:
                setattr(row, name, value)
        row.revision += 1
        return catalog_json(row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"catalog:{item_id}")


@router.post("/mock/sales")
async def mock_sale(body: MockSaleInput, request: Request, admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        return await create_mock_sale(session, **body.model_dump())
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, resource=f"bot:{body.bot_id}")
