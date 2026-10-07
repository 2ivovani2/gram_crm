from __future__ import annotations

import re
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from pydantic import model_validator
from sqlalchemy import Integer, and_, case, cast, func, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from .content_compiler import AttachmentSpec, CompiledOperation, compile_step
from .message_catalog import CatalogStep
from .metrics import AD_CLICKS, AD_DELIVERIES
from .models import AdCreative, AdImpression, DeliveryOperation, FeatureFlag

AD_FLAG = "welcome_advertising"


class AdvertisingStep(CatalogStep):
    @model_validator(mode="after")
    def single_step(self) -> AdvertisingStep:
        if self.delay_after_seconds or len(self.attachments) > 3:
            raise ValueError("Реклама содержит одно сообщение, максимум три файла и не имеет задержки")
        if self.payload.get("sequence") is not None or self.payload.get("items") is not None:
            raise ValueError("Составные сообщения не поддерживаются в рекламе")
        for media in self.attachments:
            if not re.fullmatch(r"catalog/uploads/[a-f0-9]{64}\.[a-z0-9]{1,10}", media.storage_key):
                raise ValueError("Используйте файл, загруженный в административном редакторе")
            if media.media_type in {"sticker", "video_note"}:
                raise ValueError("Этот формат не поддерживает текст сообщения")
        if self.keyboard and any(b["action_type"] != "url" for row in self.keyboard["rows"] for b in row):
            raise ValueError("Реклама поддерживает только кнопки со ссылками")
        operations = compile_step(self.payload, [AttachmentSpec(**m.model_dump()) for m in self.attachments], self.keyboard)
        if not operations or any(operation.operation_type not in {
            "text", "photo", "video", "animation", "document", "audio", "voice", "media_group",
        } for operation in operations):
            raise ValueError("Недопустимый формат рекламного сообщения")
        return self


@dataclass(frozen=True)
class ScheduledAd:
    impression: AdImpression
    operations: list[CompiledOperation]


# Keep the old text/CTA reader for historical creatives and old tracking links.
@dataclass(frozen=True)
class AdCreativeInput:
    name: str
    text: str
    entities: list[dict[str, Any]]
    cta_text: str = ""
    cta_url: str = ""
    weight: int = 1


def validate_ad_creative(value: AdCreativeInput) -> None:
    if not value.name.strip() or len(value.name.strip()) > 128:
        raise ValueError("Advertising name must contain 1 to 128 characters")
    if not value.text.strip() or len(value.text) > 4096:
        raise ValueError("Advertising text must contain 1 to 4096 characters")
    if bool(value.cta_text) != bool(value.cta_url):
        raise ValueError("CTA text and URL must be configured together")
    if value.cta_url:
        parsed = urlsplit(value.cta_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Advertising CTA must use an absolute HTTP(S) URL")


def advertising_payload(creative: AdCreative, public_token: uuid.UUID, public_service_base_url: str) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "text", "text": creative.text, "entities": creative.entities}
    if creative.cta_text and creative.cta_url:
        payload["keyboard"] = {"kind": "inline", "rows": [[{"text": creative.cta_text, "action_type": "url",
            "value": f"{public_service_base_url.rstrip('/')}/ad/{public_token}", "style": "default"}]]}
    return payload


def creative_spec(creative: AdCreative) -> dict[str, Any]:
    if creative.spec:
        return deepcopy(creative.spec)
    payload = advertising_payload(creative, uuid.uuid4(), "")
    keyboard = payload.pop("keyboard", None)
    if keyboard:
        keyboard["rows"][0][0]["value"] = creative.cta_url
    return {"payload": payload, "attachments": [], "keyboard": keyboard, "delay_after_seconds": 0}


def advertising_state(flag: FeatureFlag | None) -> dict[str, Any]:
    config = flag.config if flag else {}
    return {"enabled": bool(flag and flag.enabled), "creative_id": config.get("creative_id"),
            "revision": int(config.get("revision", 0))}


async def update_advertising_state(session: AsyncSession, *, enabled: bool, creative_id: int | None,
                                   expected_revision: int) -> dict[str, Any]:
    # Migration seeds this singleton. A single locked row serializes every selection/toggle.
    flag = await session.get(FeatureFlag, AD_FLAG, with_for_update=True)
    if flag is None or advertising_state(flag)["revision"] != expected_revision:
        raise ValueError("conflict")
    if enabled and creative_id is None:
        raise ValueError("Выберите сообщение перед включением рекламы")
    if creative_id is not None and await session.get(AdCreative, creative_id) is None:
        raise ValueError("Сообщение не найдено")
    flag.enabled = enabled
    flag.config = {"creative_id": creative_id, "revision": expected_revision + 1}
    return advertising_state(flag)


def compile_ad(creative: AdCreative, token: uuid.UUID, base_url: str) -> tuple[list[CompiledOperation], list[dict[str, Any]]]:
    step = AdvertisingStep.model_validate(creative_spec(creative))
    keyboard = deepcopy(step.keyboard)
    links: list[dict[str, Any]] = []
    if keyboard:
        for row in keyboard["rows"]:
            for button in row:
                links.append({"text": button["text"], "url": button["value"], "clicks": 0})
                button["value"] = f"{base_url.rstrip('/')}/ad/{token}/{len(links) - 1}"
    operations = compile_step(step.payload, [AttachmentSpec(**m.model_dump()) for m in step.attachments], keyboard)
    return operations, links


async def choose_ad(session: AsyncSession, *, owner_id: int, bot_id: int, channel_id: int,
                    contact_id: int, flow_delivery_id: int, public_service_base_url: str) -> ScheduledAd | None:
    # One MVCC statement snapshots both the selection and the saved creative without webhook locks.
    creative = await session.scalar(select(AdCreative).join(FeatureFlag,
        AdCreative.id == FeatureFlag.config["creative_id"].astext.cast(Integer)).where(
            FeatureFlag.key == AD_FLAG, FeatureFlag.enabled.is_(True)))
    if creative is None:
        return None
    token = uuid.uuid4()
    operations, links = compile_ad(creative, token, public_service_base_url)
    impression = AdImpression(public_token=token, creative_id=creative.id, creative_revision=creative.revision,
        owner_id=owner_id, bot_id=bot_id, channel_id=channel_id, contact_id=contact_id,
        flow_delivery_id=flow_delivery_id, status="scheduled", destination_url="", links=links)
    session.add(impression)
    return ScheduledAd(impression=impression, operations=operations)


def ad_operation_condition() -> ColumnElement[bool]:
    # Advertising is the final suffix of a flow. The existing FK anchors its first call;
    # old single-call advertisements retain exactly the same membership.
    first = aliased(DeliveryOperation)
    first_position = (select(first.position).where(first.id == AdImpression.operation_id)
                      .correlate(AdImpression).scalar_subquery())
    return and_(AdImpression.flow_delivery_id == DeliveryOperation.flow_delivery_id,
                DeliveryOperation.position >= first_position)


async def mark_ad_operation(session: AsyncSession, operation_id: int, *, status: str, error: str = "") -> None:
    impression = await session.scalar(select(AdImpression).join(DeliveryOperation, ad_operation_condition())
        .where(DeliveryOperation.id == operation_id).with_for_update(of=AdImpression))
    if impression is None or impression.status in {"sent", "failed", "cancelled"}:
        return
    if status == "sent":
        unfinished = await session.scalar(select(DeliveryOperation.id).join(AdImpression, ad_operation_condition())
            .where(AdImpression.id == impression.id, DeliveryOperation.status != "sent").limit(1))
        if unfinished is not None:
            return
        impression.shown_at = datetime.now(UTC)
    impression.status, impression.error = status, error[:500]
    AD_DELIVERIES.labels(status).inc()


async def record_ad_click(session: AsyncSession, public_token: uuid.UUID, button_index: int | None = None) -> str | None:
    impression = await session.scalar(select(AdImpression).where(
        AdImpression.public_token == public_token, AdImpression.status == "sent").with_for_update())
    if impression is None:
        return None
    destination = impression.destination_url
    if button_index is not None:
        links = deepcopy(impression.links or [])
        if not 0 <= button_index < len(links):
            return None
        destination = str(links[button_index]["url"])
        links[button_index]["clicks"] += 1
        impression.links = links
    if not destination:
        return None
    now = datetime.now(UTC)
    impression.click_count += 1
    impression.first_clicked_at = impression.first_clicked_at or now
    impression.last_clicked_at = now
    await session.commit()
    AD_CLICKS.inc()
    return destination


def advertising_delivery_status(period: ColumnElement[bool]) -> tuple[Any, Any]:
    priorities = ("failed", "cancelled", "processing", "retry", "scheduled", "sent")
    calls = (select(AdImpression.id.label("impression_id"),
        func.min(case(*[(DeliveryOperation.status == value, i) for i, value in enumerate(priorities)],
                      else_=4)).label("priority"))
        .join(DeliveryOperation, ad_operation_condition()).where(period)
        .group_by(AdImpression.id).subquery())
    delivery_status = case((AdImpression.status.in_(("sent", "failed", "cancelled")), AdImpression.status),
        *[(calls.c.priority == i, value) for i, value in enumerate(priorities)], else_=AdImpression.status)
    return calls, delivery_status


async def ad_statistics(session: AsyncSession, days: int = 30) -> list[dict[str, Any]]:
    period = true() if days == 0 else AdImpression.selected_at >= datetime.now(UTC) - timedelta(days=days)
    # One aggregate per logical advertisement, even when Telegram splits its media.
    calls, delivery_status = advertising_delivery_status(period)
    rows = (await session.execute(select(AdCreative,
        *[func.count(AdImpression.id).filter(delivery_status == value).label(value)
          for value in ("sent", "scheduled", "processing", "retry", "failed", "cancelled")],
        func.count(AdImpression.id).filter(AdImpression.first_clicked_at.is_not(None)).label("clicked_deliveries"),
        func.coalesce(func.sum(AdImpression.click_count), 0).label("clicks"),
        func.max(AdImpression.shown_at).label("last_sent_at"))
        .outerjoin(AdImpression, and_(AdImpression.creative_id == AdCreative.id, period))
        .outerjoin(calls, calls.c.impression_id == AdImpression.id)
        .group_by(AdCreative.id).order_by(AdCreative.id.desc()))).all()
    link = func.jsonb_array_elements(AdImpression.links).table_valued("value").lateral()
    value = cast(link.c.value, JSONB)
    button_text, button_url = value["text"].astext, value["url"].astext
    button_rows = (await session.execute(select(AdImpression.creative_id,
        button_text, button_url,
        func.sum(cast(value["clicks"].astext, Integer)))
        .select_from(AdImpression).join(link, true()).where(period)
        .group_by(AdImpression.creative_id, button_text, button_url))).all()
    buttons: dict[int, list[dict[str, Any]]] = {}
    for creative_id, text, url, clicks in button_rows:
        buttons.setdefault(creative_id, []).append({"text": text, "url": url, "clicks": int(clicks or 0)})
    result = []
    for row in rows:
        creative = row[0]
        stats = {key: row._mapping[key] for key in (
            "sent", "scheduled", "processing", "retry", "failed", "cancelled", "clicked_deliveries", "clicks", "last_sent_at")}
        stats["ctr"] = stats["clicked_deliveries"] / stats["sent"] if stats["sent"] else 0.0
        stats["buttons"] = buttons.get(creative.id, [])
        result.append({"id": creative.id, "name": creative.name, "revision": creative.revision,
                       "spec": creative_spec(creative), "updated_at": creative.updated_at, "stats": stats})
    return result
