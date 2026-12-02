from __future__ import annotations

import asyncio
import hmac
import json
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from .crypto import TokenKeyring
from .models import InboxEvent, ManagedBot, Outbox

router = APIRouter()
TOKEN_PATTERN = re.compile(r"\b\d{6,16}:[A-Za-z0-9_-]{25,100}\b")


async def bounded_update(request: Request) -> dict[str, Any]:
    limit = request.app.state.settings.max_webhook_body_bytes
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, "Слишком большое событие")
    try:
        update = json.loads(body)
        if not isinstance(update, dict):
            raise ValueError
        identifier = update.get("update_id")
        if type(identifier) is not int or not 0 <= identifier <= 2**63 - 1:
            raise ValueError
        for name in ("message", "callback_query", "pre_checkout_query", "my_chat_member", "chat_join_request"):
            node = update.get(name)
            if node is not None and not isinstance(node, dict):
                raise ValueError
            if isinstance(node, dict):
                for child in ("from", "chat", "message", "new_chat_member", "old_chat_member"):
                    if child in node and not isinstance(node[child], dict):
                        raise ValueError
                if name == "my_chat_member":
                    for child in ("old_chat_member", "new_chat_member"):
                        member = node.get(child, {})
                        if "user" in member and not isinstance(member["user"], dict):
                            raise ValueError
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "Некорректное событие") from exc
    return update


def actor_id(update: dict[str, Any]) -> int | None:
    sender = (update.get("pre_checkout_query") or update.get("callback_query") or update.get("message")
              or update.get("chat_join_request") or {}).get("from", {})
    value = sender.get("id") if isinstance(sender, dict) else None
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


async def store(request: Request, secret: str, bot_id: int | None, *, interface_id: int | None = None) -> dict[str, bool]:
    settings = request.app.state.settings
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not supplied or not supplied.isascii() or not hmac.compare_digest(secret, supplied):
        raise HTTPException(403, "Нет доступа")
    try:
        async with asyncio.timeout(2.5):
            async with request.app.state.sessions() as session:
                if bot_id is not None:
                    bot = await session.get(ManagedBot, bot_id)
                    if not bot or bot.status == "detached" or not bot.webhook_secret or not hmac.compare_digest(
                        bot.webhook_secret, secret
                    ):
                        raise HTTPException(403, "Нет доступа")
                elif not secret or not hmac.compare_digest(secret, (
                    settings.retired_interface_webhook_secret if interface_id and interface_id != settings.interface_bot_id
                    else settings.interface_webhook_secret
                )):
                    raise HTTPException(403, "Нет доступа")
                update = await bounded_update(request)
                keyring = TokenKeyring.parse(settings.token_encryption_keys)
                message = update.get("message") or {}
                payment = bool(update.get("pre_checkout_query") or message.get("successful_payment")
                               or message.get("refunded_payment"))
                realm = "test" if settings.telegram_test_environment else "live"
                if settings.circles_enabled and bot_id is None:
                    interface_id = interface_id or settings.interface_bot_id
                    if interface_id != settings.interface_bot_id and not payment:
                        return {"ok": True}
                suffix = (f"interface:{interface_id}" if interface_id and
                          interface_id != settings.legacy_interface_bot_id else bot_id or "owner")
                source = ((f"payment:stars:{realm}:{suffix}") if payment
                          else f"client:{bot_id}" if bot_id is not None
                          else f"owner:{interface_id}" if interface_id and interface_id != settings.legacy_interface_bot_id else "owner")
                identifier = await session.scalar(insert(InboxEvent).values(
                    source_key=source, update_id=update["update_id"], actor_telegram_id=actor_id(update),
                    bot_id=bot_id, interface_bot_id=interface_id, payload_ciphertext=keyring.encrypt(json.dumps(update)),
                ).on_conflict_do_nothing(index_elements=["source_key", "update_id"]).returning(InboxEvent.id))
                # Remove a token message before potentially slow onboarding; both intents commit together.
                content = str(message.get("text") or message.get("caption") or "")
                if identifier is not None and bot_id is None and TOKEN_PATTERN.search(content):
                    chat = message.get("chat") or {}
                    if chat.get("type") == "private" and type(chat.get("id")) is int and type(message.get("message_id")) is int:
                        session.add(Outbox(chat_id=chat["id"], interface_bot_id=interface_id, method="deleteMessage", payload_ciphertext=keyring.encrypt(
                            json.dumps({"chat_id": chat["id"], "message_id": message["message_id"]})
                        )))
                await session.commit()
    except (SQLAlchemyError, TimeoutError) as exc:
        raise HTTPException(503, "Приём временно недоступен. Telegram повторит событие.") from exc
    return {"ok": True}


@router.post("/webhooks/owner")
async def owner_webhook(request: Request) -> dict[str, bool]:
    settings = request.app.state.settings
    predecessor = settings.retired_interface_bot_id
    secret = settings.retired_interface_webhook_secret if predecessor and predecessor != settings.interface_bot_id else settings.interface_webhook_secret
    return await store(request, secret, None, interface_id=predecessor or settings.interface_bot_id)


@router.post("/webhooks/clients/{bot_id}")
async def client_webhook(bot_id: int, request: Request) -> dict[str, bool]:
    return await store(request, request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), bot_id)


@router.post("/webhooks/interfaces/{interface_id}")
async def interface_webhook(interface_id: int, request: Request) -> dict[str, bool]:
    settings = request.app.state.settings
    if not settings.circles_enabled or interface_id != settings.interface_bot_id:
        raise HTTPException(404, "Бот недоступен")
    return await store(request, settings.interface_webhook_secret, None, interface_id=interface_id)
