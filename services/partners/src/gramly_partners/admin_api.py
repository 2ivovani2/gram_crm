from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select

from .admin_filters import RecordFiltersDep
from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep, require_permission
from .content_models import BundleMedia
from .models import CatalogItem, Faq, InboxEvent, ManagedBot, Media, Owner, PayoutRequest, Program, Sale
from .services import (
    bots_json,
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
    description: str = Field(default="", max_length=8192)
    media_id: str | None = Field(default=None, min_length=36, max_length=36)
    media_ids: list[str] = Field(default_factory=list)
    sort_order: int = Field(default=0, ge=0, le=1000000)

    @model_validator(mode="after")
    def immutable_media(self):
        if self.media_id and self.media_ids:
            raise ValueError("Укажите media_ids или один legacy media_id")
        ids = self.media_ids or ([self.media_id] if self.media_id else [])
        if not ids or len(ids) != len(set(ids)) or any(len(value) != 36 for value in ids):
            raise ValueError("Добавьте разные видеофайлы")
        return self


class CatalogEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=8192)
    state: Literal["draft", "published", "archived", "deleted"] | None = None
    sort_order: int | None = Field(default=None, ge=0, le=1000000)
    revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=512)

    @model_validator(mode="after")
    def actual_change(self):
        if not any(value is not None for value in self.model_dump(exclude={"revision", "reason"}).values()):
            raise ValueError("Укажите изменение комплекта")
        return self


class CatalogPrice(BaseModel):
    price_usd: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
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


async def catalog_json(session, request, row: CatalogItem, media_ids=None) -> dict:
    if media_ids is None:
        media_ids = list(await session.scalars(select(BundleMedia.media_id).where(BundleMedia.catalog_item_id == row.id)
                                               .order_by(BundleMedia.position)))
    ids = media_ids or [row.media_id]
    prefix = "/api/admin/v1/partners"
    urls = [f"{prefix}/media/{value}" for value in ids]
    return {"id": row.id, "title": row.title, "description": row.description, "media_id": ids[0],
            "media_ids": ids, "preview_url": urls[0], "preview_urls": urls, "state": row.state,
            "publication_version": row.publication_version,
            "price_usd": usd(row.price_cents) if row.price_cents is not None else None,
            "sort_order": row.sort_order, "revision": row.revision}


def faq_json(row: Faq) -> dict:
    return {"id": row.id, "question": row.question, "answer": row.answer, "revision": row.revision}


@router.get("/summary")
async def summary(admin: AdminDep, session: SessionDep, settings: SettingsDep,
                   mode: Literal["test", "live"] | None = None) -> dict:
    is_test = (mode or settings.default_ledger_mode) == "test"
    from .maintenance import cached_report

    async def collect() -> dict:
        sale = (await session.execute(select(func.count(Sale.id), func.coalesce(func.sum(Sale.gross_cents), 0),
                                            func.coalesce(func.sum(Sale.owner_cents), 0),
                                            func.coalesce(func.sum(Sale.platform_cents), 0))
                                     .where(Sale.is_test.is_(is_test), Sale.status == "confirmed"))).one()
        return {"is_test": is_test, "owners_count": await session.scalar(select(func.count(Owner.id))),
                "bots_count": await session.scalar(select(func.count(ManagedBot.id))),
                "active_bots_count": await session.scalar(select(func.count(ManagedBot.id))
                                                           .where(ManagedBot.status == "active")),
                "sales_count": sale[0], "sales_usd": usd(sale[1]), "owner_income_usd": usd(sale[2]),
                "platform_income_usd": usd(sale[3]),
                "pending_payouts": await session.scalar(select(func.count(PayoutRequest.id))
                                                         .where(PayoutRequest.status.in_(["requested", "approved", "processing", "unknown"]),
                                                                PayoutRequest.is_test.is_(is_test))),
                "queue_depth": await session.scalar(select(func.count(InboxEvent.id))
                                                      .where(InboxEvent.status.in_(["pending", "processing"])))}

    try:
        result = await cached_report(session, f"summary:{is_test}", {}, collect)
    except HTTPException:
        await session.commit()
        raise
    await session.commit()
    return result


@router.get("/owners")
async def owners(admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    where = filters.conditions(Owner.id, Owner.telegram_id, Owner.username, Owner.first_name, created_at=Owner.created_at)
    rows = (await session.execute(select(Owner, func.count(ManagedBot.id)).outerjoin(
        ManagedBot, ManagedBot.owner_id == Owner.id).where(*where).group_by(Owner.id).order_by(Owner.id)
        .offset((filters.page - 1) * 25).limit(25))).all()
    return {"items": [{"id": row.id, "telegram_id": row.telegram_id, "first_name": row.first_name,
                        "username": row.username, "bots_count": count} for row, count in rows],
            "total": await session.scalar(select(func.count(Owner.id)).where(*where)), "page": filters.page, "page_size": 25}


@router.get("/bots")
async def bots(admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    where = filters.conditions(ManagedBot.id, ManagedBot.telegram_id, ManagedBot.owner_id, ManagedBot.username,
                               ManagedBot.title, created_at=ManagedBot.created_at, state=ManagedBot.status)
    rows = (await session.scalars(select(ManagedBot).where(*where).order_by(ManagedBot.id)
                                  .offset((filters.page - 1) * 25).limit(25))).all()
    return {"items": await bots_json(session, list(rows)),
            "total": await session.scalar(select(func.count(ManagedBot.id)).where(*where)), "page": filters.page, "page_size": 25}


@router.get("/sales")
async def sales(admin: AdminDep, session: SessionDep, settings: SettingsDep, filters: RecordFiltersDep) -> dict:
    where = [Sale.is_test.is_((filters.mode or settings.default_ledger_mode) == "test"),
             *filters.conditions(Sale.id, Sale.buyer_telegram_id, Sale.buyer_username, Sale.provider_reference,
                                  Sale.owner_id, ManagedBot.title, ManagedBot.username,
                                  created_at=Sale.created_at, state=Sale.status)]
    query = select(Sale, ManagedBot).join(ManagedBot, ManagedBot.id == Sale.bot_id).where(*where)
    rows = (await session.execute(query.order_by(Sale.id.desc()).offset((filters.page - 1) * 25).limit(25))).all()
    return {"items": [sale_json(sale, bot) for sale, bot in rows],
            "total": await session.scalar(select(func.count()).select_from(query.subquery())), "page": filters.page, "page_size": 25}


@router.get("/payouts")
async def payouts(admin: AdminDep, session: SessionDep, settings: SettingsDep, filters: RecordFiltersDep) -> dict:
    where = [PayoutRequest.is_test.is_((filters.mode or settings.default_ledger_mode) == "test"),
             *filters.conditions(PayoutRequest.id, PayoutRequest.owner_id, PayoutRequest.recipient_telegram_id,
                                  created_at=PayoutRequest.created_at, state=PayoutRequest.status)]
    rows = (await session.scalars(select(PayoutRequest).where(*where).order_by(PayoutRequest.id.desc())
                                  .offset((filters.page - 1) * 25).limit(25))).all()
    return {"items": [payout_json(row) for row in rows],
            "total": await session.scalar(select(func.count(PayoutRequest.id)).where(*where)), "page": filters.page, "page_size": 25}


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
async def catalog(request: Request, admin: AdminDep, session: SessionDep, filters: RecordFiltersDep) -> dict:
    where = filters.conditions(CatalogItem.id, CatalogItem.title, CatalogItem.description, state=CatalogItem.state)
    rows = (await session.scalars(select(CatalogItem).where(*where).order_by(CatalogItem.sort_order, CatalogItem.id)
                                  .offset((filters.page - 1) * 25).limit(25))).all()
    media_by_item = {}
    if rows:
        for item_id, media_id in (await session.execute(select(BundleMedia.catalog_item_id, BundleMedia.media_id)
                .where(BundleMedia.catalog_item_id.in_([row.id for row in rows]))
                .order_by(BundleMedia.catalog_item_id, BundleMedia.position))).all():
            media_by_item.setdefault(item_id, []).append(media_id)
    return {"items": [await catalog_json(session, request, row, media_by_item.get(row.id, [])) for row in rows], "page": filters.page, "page_size": 25,
            "total": await session.scalar(select(func.count(CatalogItem.id)).where(*where))}


@router.post("/catalog")
async def catalog_create(body: CatalogInput, request: Request, admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        ids = body.media_ids or [body.media_id]
        media = list(await session.scalars(select(Media.id).where(Media.id.in_(ids))))
        if len(media) != len(ids):
            raise HTTPException(404, "Файл не найден")
        program = await session.scalar(select(Program).where(Program.slug == "circles"))
        if not program:
            raise HTTPException(409, "Программа «Кружки» ещё не настроена")
        row = CatalogItem(title=body.title, description=body.description, sort_order=body.sort_order,
                          media_id=ids[0], program_id=program.id)
        session.add(row)
        await session.flush()
        session.add_all(BundleMedia(catalog_item_id=row.id, media_id=value, position=index)
                        for index, value in enumerate(ids))
        await session.flush()
        return await catalog_json(session, request, row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, resource="catalog")


@router.patch("/catalog/{item_id}")
async def catalog_edit(item_id: int, body: CatalogEdit, request: Request,
                        admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        from .content import invalidate_bundle, trigger_allocation
        row = await session.scalar(select(CatalogItem).where(CatalogItem.id == item_id).with_for_update())
        if not row:
            raise HTTPException(404, "Материал не найден")
        check_revision(row, body.revision)
        if {"title", "description", "sort_order"}.intersection(body.model_fields_set):
            require_permission(admin, "content.edit")
        if body.state:
            require_permission(admin, {"published": "content.publish", "draft": "content.edit",
                                       "archived": "content.archive", "deleted": "content.delete"}[body.state])
            if body.state == "draft" and row.state == "published":
                require_permission(admin, "content.archive")
        if body.state and body.state != "published" and row.state == "published":
            await invalidate_bundle(session, row)
        for name, value in body.model_dump(exclude_unset=True, exclude={"revision", "reason"}).items():
            if value is not None:
                setattr(row, name, value)
        row.revision += 1
        if row.state == "published":
            await trigger_allocation(session, row.program_id)
        return await catalog_json(session, request, row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"catalog:{item_id}")


@router.patch("/catalog/{item_id}/price")
async def catalog_price(item_id: int, body: CatalogPrice, request: Request,
                         admin: MutationAdminDep, session: SessionDep) -> dict:
    async def operation() -> dict:
        row = await session.scalar(select(CatalogItem).where(CatalogItem.id == item_id).with_for_update())
        if not row:
            raise HTTPException(404, "Комплект не найден")
        check_revision(row, body.revision)
        row.price_cents, row.revision = int(body.price_usd * 100), row.revision + 1
        return await catalog_json(session, request, row)
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, reason=body.reason, resource=f"catalog-price:{item_id}")


@router.post("/mock/sales")
async def mock_sale(body: MockSaleInput, request: Request, admin: MutationAdminDep, session: SessionDep) -> dict:
    if not admin.is_super_admin:
        raise HTTPException(403, "Тестовые начисления доступны только защищённому администратору")
    async def operation() -> dict:
        return await create_mock_sale(session, **body.model_dump())
    return await mutate(request, session, f"admin:{admin.username}", body.model_dump(mode="json"), operation,
                        actor=admin.username, resource=f"bot:{body.bot_id}")
