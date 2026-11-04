"""Durable, revision-bound owner navigation; business state stays in its own FSM."""
from __future__ import annotations

import copy
import html
import json
import secrets
from typing import Any

from sqlalchemy import select

from .models import Outbox, Owner, OwnerState

RENDER_METHOD = "renderOwnerScreen"


def ui_data(state: OwnerState) -> dict[str, Any]:
    data = state.data if isinstance(state.data, dict) else {}
    raw = data.get("ui")
    ui = dict(raw) if isinstance(raw, dict) else {}
    for key, kind in (("pages", list), ("actions", dict), ("markup", dict), ("page", int), ("message_id", int), ("retired_ids", list)):
        if key in ui and not isinstance(ui[key], kind):
            ui.pop(key)
    if any(not isinstance(page, str) for page in ui.get("pages", [])):
        ui.pop("pages", None)
    return ui


def save_ui(state: OwnerState, ui: dict[str, Any]) -> None:
    state.data = {**(state.data or {}), "ui": ui}


def split_plain(value: str, budget: int = 3300) -> list[str]:
    chunks, chunk, units = [], [], 0
    for character in value:
        cost = 2 if ord(character) > 0xFFFF else 1
        if units + cost > budget:
            chunks.append("".join(chunk))
            chunk, units = [], 0
        chunk.append(character)
        units += cost
    return [*chunks, "".join(chunk)]


def section_pages(title: str, body: str, footer: str = "") -> list[str]:
    title = html.escape(title[:256])
    return [f"<b>{title}</b>\n\n<blockquote>{html.escape(chunk)}</blockquote>"
            + (f"\n\n{html.escape(footer)}" if footer else "")
            for chunk in split_plain(body, max(256, 2500 - len(title.encode("utf-16-le")) // 2 - len(footer.encode("utf-16-le")) // 2))]


def encoded_markup(ui: dict[str, Any]) -> dict[str, Any]:
    markup = copy.deepcopy(ui.get("markup") or {"inline_keyboard": []})
    pages = ui.get("pages") or [""]
    page = int(ui.get("page") or 0)
    if len(pages) > 1:
        controls = []
        if page:
            controls.append({"text": "‹ Назад", "callback_data": f"page:{page - 1}"})
        if page + 1 < len(pages):
            controls.append({"text": "Далее ›", "callback_data": f"page:{page + 1}"})
        markup["inline_keyboard"].insert(0, controls)
    actions = {}
    for row in markup["inline_keyboard"]:
        for button in row:
            if "callback_data" in button:
                token = f"ui:{ui['revision']}:{len(actions)}"
                actions[token] = button["callback_data"]
                button["callback_data"] = token
    ui["actions"] = actions
    return markup


def screen_payload(state: OwnerState, chat_id: int, ui: dict[str, Any]) -> dict[str, Any]:
    pages = ui.get("pages") or ["Откройте меню командой /start."]
    page = max(0, min(int(ui.get("page") or 0), len(pages) - 1))
    ui["page"] = page
    message = pages[page]
    if len(pages) > 1:
        message += f"\n\n<i>{page + 1} / {len(pages)}</i>"
    payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}, "reply_markup": encoded_markup(ui),
               "_ui": {"owner_id": state.owner_id, "revision": ui["revision"],
                       "started_at": ui.get("started_at")}}
    save_ui(state, ui)
    return payload


def stage_screen(session, keyring, chat_id: int, message: str, markup: dict | None = None,
                 *, pages: list[str] | None = None) -> None:
    state = session.info.get("owner_ui_state")
    modern = bool(ui_data(state)) if state is not None else chat_id in session.info.get("owner_ui_modern_notices", ())
    if not session.info.get("owner_ui_enabled", True) and not modern:
        for page in pages or [message]:
            payload = {"chat_id": chat_id, "text": page, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": True}}
            if markup is not None:
                payload["reply_markup"] = markup
            session.add(Outbox(chat_id=chat_id, method="sendMessage",
                               payload_ciphertext=keyring.encrypt(json.dumps(payload))))
        return
    if state is None:
        # Async lifecycle results are notices: delivery preserves a newer form and its controls.
        payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}, "_notice": True}
        if markup is not None:
            payload["reply_markup"] = markup
        if session.info.get("owner_ui_request_id"):
            payload["_request_id"] = session.info["owner_ui_request_id"]
    else:
        ui = ui_data(state)
        ui.update(revision=secrets.token_hex(6), pages=pages or [message], page=0,
                  route=session.info.get("owner_ui_route", "menu"),
                  request_id=session.info.get("owner_ui_request_id"),
                  started_at=session.info.get("owner_event_created_at"),
                  markup=markup if markup is not None else ui.get("markup") or {"inline_keyboard": []})
        payload = screen_payload(state, chat_id, ui)
    session.add(Outbox(chat_id=chat_id, method=RENDER_METHOD,
                       payload_ciphertext=keyring.encrypt(json.dumps(payload))))


async def owner_state(session, chat_id: int, *, lock: bool = False) -> OwnerState | None:
    owners = select(Owner).where(Owner.telegram_id == chat_id)
    owner = await session.scalar(owners.with_for_update() if lock else owners)
    if owner is None:
        return None
    query = select(OwnerState).where(OwnerState.owner_id == owner.id)
    state = await session.scalar(query.with_for_update() if lock else query)
    if state is None and lock:
        state = OwnerState(owner_id=owner.id, step="menu", revision=1, data={})
        session.add(state)
        await session.flush()
    return state


def cleanup_input(session, keyring, chat_id: int, message_id: Any) -> None:
    if type(message_id) is int:
        session.add(Outbox(chat_id=chat_id, method="deleteMessage", payload_ciphertext=keyring.encrypt(
            json.dumps({"chat_id": chat_id, "message_id": message_id}))))


async def prepare_owner_notice(session, settings, chat_id: int) -> None:
    session.info["owner_ui_enabled"] = settings.owner_ui_enabled
    if not settings.owner_ui_enabled:
        state = await owner_state(session, chat_id)
        modern = session.info.setdefault("owner_ui_modern_notices", set())
        if state is not None and ui_data(state):
            modern.add(chat_id)
        else:
            modern.discard(chat_id)
