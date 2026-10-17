"""One opt-in channel post, fed by snapshots under the existing collector lock.

Release explicitly enables FLAG with the required channel_id and status=ready.
After an uncertain send, inspect the channel and bind the existing message_id
with status=active; never automatically reset it to ready and send again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageDraw
from sqlalchemy import BigInteger, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from .config import get_settings
from .models import DashboardSnapshot, FeatureFlag, ViewChannelSnapshot
from .retention_stats import contacts_ever_query, registry_ready
from .view_reports import INK, LIME, MUTED, PAPER, SURFACE, _font

logger = logging.getLogger(__name__)
FLAG = "public_live_statistics"
KEY = "public:live"
SNAPSHOTS = ("hello:7:users", "view:7:users", "view:7:usage")
MINSK = ZoneInfo("Europe/Minsk")


def count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Public counter unavailable")
    return value


def assemble(rows: dict[str, DashboardSnapshot], owners: int, contacts: int, channels: int,
             now: datetime) -> dict[str, Any]:
    dates = [(now.astimezone(MINSK).date() - timedelta(days=i)) for i in reversed(range(7))]
    sources = [rows[key] for key in SNAPSHOTS]
    for row in sources:
        if not 0 <= (now - row.collected_at).total_seconds() <= 600:
            raise ValueError("Public source stale")
        if datetime.fromisoformat(row.payload["period_start"]).astimezone(MINSK).date() != dates[0]:
            raise ValueError("Public source period stale")
    series = []
    for key in SNAPSHOTS[:2]:
        values = {date.fromisoformat(item["date"]): count(item["value"])
                  for item in rows[key].payload["series"]}
        series.append([values.get(day, 0) for day in dates])
    usage = rows[SNAPSHOTS[2]].payload["totals"]
    return {
        "users": count(owners), "contacts": count(contacts), "view_channels": count(channels),
        "view_users": count(rows[SNAPSHOTS[1]].payload["total"]),
        "view_analyses": sum(count(item["value"]) for item in usage if item["status"] == "completed"),
        "dates": [day.isoformat() for day in dates], "hello_new": series[0], "view_new": series[1],
        "as_of": min(row.collected_at for row in sources).isoformat(),
    }


async def snapshot(sessions: Any, inventory: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    observed = datetime.now(UTC)
    if inventory is None or not 0 <= (observed - now).total_seconds() <= 600:
        raise ValueError("Public inventory unavailable")
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        if not await registry_ready(session, get_settings().contact_registry_hmac_key):
            raise ValueError("Public contact registry incomplete")
        contacts = await session.scalar(select(contacts_ever_query().cast(BigInteger)))
        channels = await session.scalar(select(func.count(func.distinct(ViewChannelSnapshot.channel_id))))
        rows = (await session.scalars(select(DashboardSnapshot).where(
            DashboardSnapshot.key.in_(SNAPSHOTS)))).all()
        data = assemble({row.key: row for row in rows}, inventory["owners_total"], contacts, channels, observed)
        data["as_of"] = min(datetime.fromisoformat(data["as_of"]), now).isoformat()
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        await session.execute(insert(DashboardSnapshot).values(
            key=KEY, payload=data, collected_at=datetime.fromisoformat(data["as_of"]),
        ).on_conflict_do_update(index_elements=[DashboardSnapshot.key], set_={
            "payload": data, "collected_at": datetime.fromisoformat(data["as_of"]),
        }, where=DashboardSnapshot.collected_at <= datetime.fromisoformat(data["as_of"])))
    return data


def caption(data: dict[str, Any], *, premium: bool = True) -> str:
    def number(key: str) -> str:
        return f"{count(data[key]):,}".replace(",", " ")
    at = datetime.fromisoformat(data["as_of"]).astimezone(MINSK)
    body = (
        '<tg-emoji emoji-id="5332587465788106352">🐊</tg-emoji> <b>Gramly — live-статистика</b>\n\n'
        f'<tg-emoji emoji-id="5429178965287782978">💚</tg-emoji> Пользователей Gramly: <b>{number("users")}</b>\n'
        f'<tg-emoji emoji-id="5443038326535759644">💬</tg-emoji> Контактов в ботах за всё время: <b>{number("contacts")}</b>\n\n'
        '<tg-emoji emoji-id="5429419796988970289">🔎</tg-emoji> <b>Gramly View</b>\n'
        f'<tg-emoji emoji-id="5244837092042750681">📈</tg-emoji> Пользователей: <b>{number("view_users")}</b>\n'
        f'<tg-emoji emoji-id="5424818078833715060">📣</tg-emoji> Каналов в базе аналитики: <b>{number("view_channels")}</b>\n'
        f'<tg-emoji emoji-id="5429501538806548545">✅</tg-emoji> Успешных анализов за 7 дней: <b>{number("view_analyses")}</b>\n\n'
        f"Данные на {at:%d.%m.%Y %H:%M}"
    )

    return body if premium else re.sub(r'<tg-emoji emoji-id="[0-9]+">.*?</tg-emoji> ', "", body)


def chart(data: dict[str, Any]) -> bytes:
    image = Image.new("RGB", (1100, 640), INK)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 24, 1076, 616), radius=24, fill=SURFACE)
    draw.text((64, 50), "Новые пользователи за 7 дней", font=_font(34, bold=True), fill=PAPER)
    purple = "#CD7BE5"
    for x, name, color in ((66, "Hello", LIME), (242, "View", purple)):
        draw.rounded_rectangle((x, 110, x + 18, 128), radius=4, fill=color)
        draw.text((x + 30, 103), name, font=_font(24), fill=PAPER)
    maximum = max(4, *data["hello_new"], *data["view_new"])
    ceiling = ((maximum + 3) // 4) * 4
    left, right, top, bottom = 100, 1020, 190, 510
    for tick in range(5):
        y = bottom - (bottom - top) * tick / 4
        draw.line((left, y, right, y), fill="#303633", width=1)
        draw.text((left - 18, y), str(ceiling * tick // 4), font=_font(18), fill=MUTED, anchor="rm")
    for i, raw_day in enumerate(data["dates"]):
        center = left + (right - left) * (i + .5) / 7
        for offset, values, color in ((-26, data["hello_new"], LIME), (5, data["view_new"], purple)):
            value = count(values[i])
            y = bottom - (bottom - top) * value / ceiling
            if value:
                draw.rectangle((center + offset, y, center + offset + 21, bottom), fill=color)
            draw.text((center + offset + 10, y - 8), str(value), font=_font(18), fill=PAPER, anchor="ms")
        day = date.fromisoformat(raw_day)
        draw.text((center, 536), day.strftime("%d.%m"), font=_font(21), fill=PAPER, anchor="mm")
    draw.text((64, 574), "Сегодня — неполный день · время Минска", font=_font(19), fill=MUTED)
    draw.text((1036, 574), "GRAMLY", font=_font(19, bold=True), fill=LIME, anchor="ra")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def keyboard() -> dict[str, Any]:
    settings = get_settings()
    names = (settings.interface_bot_username.lstrip("@"), settings.view_bot_username.lstrip("@"))
    if not all(re.fullmatch(r"[A-Za-z0-9_]{5,32}", name) for name in names):
        raise ValueError("Public bot links unavailable")
    return {"inline_keyboard": [[
        {"text": label, "url": f"https://t.me/{name}"}
        for label, name in zip(("Открыть Gramly", "Открыть View"), names, strict=True)
    ]]}


class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after: int = 1) -> None:
        super().__init__("Telegram rejected public statistics")
        self.code, self.description, self.retry_after = code, description, retry_after


async def telegram(client: httpx.AsyncClient, method: str, payload: dict[str, Any],
                   media: bytes | None = None) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{get_settings().interface_bot_token}/{method}"
    request_logger = logging.getLogger("httpx")
    previous_level = request_logger.level
    # HTTPX logs the full URL at INFO, including the bot token.
    request_logger.setLevel(max(previous_level, logging.WARNING))
    try:
        if media is None:
            response = await client.post(url, json=payload)
        else:
            response = await client.post(url, data={
                key: json.dumps(value) if isinstance(value, (dict, list, bool)) else str(value)
                for key, value in payload.items()
            }, files={"media": ("gramly-live.png", media, "image/png")})
    finally:
        request_logger.setLevel(previous_level)
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Telegram response unavailable")
    if not response.is_success or body.get("ok") is not True:
        raise TelegramError(int(body.get("error_code", response.status_code)),
            str(body.get("description", "")), int(body.get("parameters", {}).get("retry_after", 1)))
    result = body.get("result")
    if not isinstance(result, dict):
        raise ValueError("Telegram result unavailable")
    return result


async def save_state(sessions: Any, previous: dict[str, Any], replacement: dict[str, Any],
                     *, enabled: bool = True) -> bool:
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        changed = await session.scalar(update(FeatureFlag).where(
            FeatureFlag.key == FLAG, FeatureFlag.enabled.is_(True), FeatureFlag.config == previous,
        ).values(config=replacement, enabled=enabled).returning(FeatureFlag.key))
        return changed is not None


async def deliver(sessions: Any, client: httpx.AsyncClient, config: dict[str, Any],
                  data: dict[str, Any], now: datetime) -> None:
    if config.get("retry_at") and datetime.fromisoformat(config["retry_at"]) > now:
        return
    if config.get("as_of") and datetime.fromisoformat(config["as_of"]) > datetime.fromisoformat(data["as_of"]):
        return
    markup, body, media = keyboard(), caption(data, premium=config.get("premium_emoji", True)), chart(data)
    digest = hashlib.sha256(media).hexdigest()
    content_hash = hashlib.sha256(json.dumps([body, digest, markup], sort_keys=True).encode()).hexdigest()
    if config.get("content_hash") == content_hash:
        return
    message_id = config.get("message_id")
    current = config
    if message_id is None:
        current = {**config, "status": "sending"}
        if not await save_state(sessions, config, current):
            return
    try:
        payload = {"chat_id": config["channel_id"], "caption": body, "parse_mode": "HTML",
                   "reply_markup": markup, "show_caption_above_media": True}
        if message_id is None:
            sent = await telegram(client, "sendPhoto", {**payload, "photo": "attach://media",
                "disable_notification": True}, media)
            message_id = count(sent["message_id"])
            if not message_id:
                raise ValueError("Telegram message identity unavailable")
        elif config.get("chart_hash") != digest:
            await telegram(client, "editMessageMedia", {"chat_id": config["channel_id"],
                "message_id": message_id, "reply_markup": markup, "media": {
                    "type": "photo", "media": "attach://media", "caption": body,
                    "parse_mode": "HTML", "show_caption_above_media": True}}, media)
        else:
            await telegram(client, "editMessageCaption", {**payload, "message_id": message_id})
    except Exception as exc:
        if isinstance(exc, TelegramError) and exc.code == 429:
            await save_state(sessions, current, {**current, "status": "active" if message_id else "ready",
                "retry_at": (now + timedelta(seconds=max(1, exc.retry_after))).isoformat()})
            return
        if isinstance(exc, TelegramError) and exc.code in (400, 403):
            if not (exc.code == 400 and message_id is not None
                    and "message is not modified" in exc.description.lower()):
                reason = "permission_denied" if exc.code == 403 else "telegram_rejected"
                await save_state(sessions, current, {**current, "status": "paused", "reason": reason},
                                 enabled=False)
                logger.warning("Public statistics paused: %s", reason)
                return
        else:
            if message_id is None:
                await save_state(sessions, current, {**current, "status": "uncertain"}, enabled=False)
            logger.warning("Public statistics delivery deferred")
            return
    saved = await save_state(sessions, current, {**current, "status": "active", "message_id": message_id,
        "as_of": data["as_of"], "chart_hash": digest, "content_hash": content_hash, "retry_at": None})
    if not saved:
        logger.warning("Public statistics result requires reconciliation")


async def update_post(sessions: Any, inventory: dict[str, Any] | None, now: datetime) -> None:
    """Called only while the dashboard collector's lock and deadline are held."""
    try:
        async with asyncio.timeout(2.5), sessions() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            flag = await session.get(FeatureFlag, FLAG)
            if flag is None or not flag.enabled:
                return
            config = dict(flag.config)
            required = await session.get(FeatureFlag, "required_news_channel")
            channel_id = int((required.config if required else {}).get("channel_id") or 0)
        if type(config.get("channel_id")) is not int or not config["channel_id"]:
            raise ValueError("Public channel unavailable")
        if config["channel_id"] != channel_id:
            await save_state(sessions, config, {**config, "status": "paused", "reason": "channel_changed"},
                             enabled=False)
            logger.warning("Public statistics paused: channel_changed")
            return
        if config.get("status") in ("sending", "uncertain", "paused"):
            await save_state(sessions, config, {**config, "status": "uncertain"}, enabled=False)
            logger.warning("Public statistics initial send requires reconciliation")
            return
        data = await snapshot(sessions, inventory, now)
        async with httpx.AsyncClient(timeout=5, limits=httpx.Limits(max_connections=1)) as client:
            await deliver(sessions, client, config, data, datetime.now(UTC))
    except Exception as exc:
        logger.warning("Public statistics unavailable class=%s", type(exc).__name__)
