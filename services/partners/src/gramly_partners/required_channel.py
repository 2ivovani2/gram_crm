"""Partners-owned membership cache, matching Hello's positive-cache/grace policy."""
from __future__ import annotations

import html
from typing import Annotated, Any

import httpx
from fastapi import Depends, HTTPException, Request

from .auth import OwnerDep, PrincipalDep, SessionDep, SettingsDep
from .models import utcnow
from .owner_ui import owner_state
from .telegram import Telegram, TelegramError

POSITIVE_CACHE_SECONDS = 60
ERROR_GRACE_SECONDS = 15 * 60


def member_allowed(status: str, is_member: bool) -> bool:
    return status in {"member", "administrator", "creator"} or (status == "restricted" and is_member)


def membership_view(settings, allowed: bool, *, unavailable: bool = False) -> dict[str, Any]:
    return {"allowed": allowed, "title": settings.required_channel_title,
            "url": settings.required_channel_url, "temporarily_unavailable": unavailable}


async def check_membership(sessions, settings, telegram: Telegram | None, telegram_id: int,
                           *, force: bool = False) -> dict[str, Any]:
    if not settings.required_channel_id:
        return membership_view(settings, True)
    now = utcnow()
    # Release the DB connection before Telegram I/O; UI/FSM updates may continue meanwhile.
    async with sessions() as session:
        state = await owner_state(session, telegram_id)
        raw = (state.data or {}).get("membership") if state else None
        cached = dict(raw) if isinstance(raw, dict) else {}
        await session.commit()
    matching = cached.get("channel_id") == settings.required_channel_id
    positive = matching and member_allowed(str(cached.get("status")), bool(cached.get("is_member")))
    checked = cached.get("checked_at")
    age = now.timestamp() - (checked if isinstance(checked, (int, float)) else 0)
    if not force and positive and 0 <= age < POSITIVE_CACHE_SECONDS:
        return membership_view(settings, True)
    try:
        if telegram is None:
            raise TelegramError("membership_unavailable")
        member = await telegram.call(settings.interface_bot_token, "getChatMember",
                                     {"chat_id": settings.required_channel_id, "user_id": telegram_id})
        if not isinstance(member, dict) or not isinstance(member.get("status"), str):
            raise TelegramError("membership_response")
    except TelegramError:
        # Grace must use the latest observation: an older in-flight check cannot undo a forced revocation.
        async with sessions() as session:
            state = await owner_state(session, telegram_id)
            raw = (state.data or {}).get("membership") if state else None
            latest = raw if isinstance(raw, dict) else {}
        checked = latest.get("checked_at")
        age = utcnow().timestamp() - (checked if isinstance(checked, (int, float)) else 0)
        allowed = (latest.get("channel_id") == settings.required_channel_id
                   and member_allowed(str(latest.get("status")), bool(latest.get("is_member")))
                   and 0 <= age < ERROR_GRACE_SECONDS)
        return membership_view(settings, allowed, unavailable=True)
    status = member["status"]
    is_member = bool(member.get("is_member", status in {"member", "administrator", "creator"}))
    allowed = member_allowed(status, is_member)
    async with sessions() as session, session.begin():
        state = await owner_state(session, telegram_id, lock=True)
        if state is not None:
            previous = (state.data or {}).get("membership")
            previous = previous if isinstance(previous, dict) else {}
            checked = previous.get("checked_at")
            # A newer same-channel observation governs both persistence and the current decision.
            if (previous.get("channel_id") == settings.required_channel_id
                    and (checked if isinstance(checked, (int, float)) else 0) > now.timestamp()):
                allowed = member_allowed(str(previous.get("status")), bool(previous.get("is_member")))
            else:
                state.data = {**(state.data or {}), "membership": {
                    "channel_id": settings.required_channel_id, "status": status,
                    "is_member": is_member, "checked_at": now.timestamp()}}
    return membership_view(settings, allowed)


def gate_screen(settings, membership: dict[str, Any]) -> tuple[str, dict]:
    text = ("<b>Новости Gramly</b>\n\n<blockquote>Подпишитесь на канал "
            f"{html.escape(settings.required_channel_title)}, чтобы пользоваться Gramly Partners.</blockquote>"
            "\n\nПосле подписки нажмите «Проверить подписку».")
    if membership.get("temporarily_unavailable"):
        text += "\n\nПроверка Telegram временно недоступна. Попробуйте ещё раз через минуту."
    rows = []
    if settings.required_channel_url:
        rows.append([{"text": "Подписаться", "url": settings.required_channel_url}])
    rows.append([{"text": "Проверить подписку", "callback_data": "required-channel:check"}])
    return text, {"inline_keyboard": rows}


async def api_membership(request: Request, owner: PrincipalDep, settings: SettingsDep,
                         *, force: bool = False) -> dict[str, Any]:
    async with httpx.AsyncClient(follow_redirects=False) as client:
        telegram = Telegram(client, settings.telegram_api_base_url,
                            test_environment=settings.telegram_test_environment)
        return await check_membership(request.app.state.sessions, settings, telegram, owner.telegram_id, force=force)


async def gated_owner(request: Request, owner: OwnerDep, settings: SettingsDep, session: SessionDep):
    await session.commit()
    membership = await api_membership(request, owner, settings)
    if not membership["allowed"]:
        raise HTTPException(403, {"code": "required_channel", "message": "Подпишитесь на новости Gramly",
                                  **membership})
    return owner


GatedOwnerDep = Annotated[Any, Depends(gated_owner)]
