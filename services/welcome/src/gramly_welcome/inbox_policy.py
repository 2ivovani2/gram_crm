"""Shared Telegram actor identity and bounded inbox priority policy."""

from typing import Any

CLIENT_URGENT_SQL = """(payload ?| ARRAY['chat_join_request','callback_query','my_chat_member']
 OR payload #>> '{message,chat,type}' = 'private')"""


def telegram_user(payload: dict[str, Any]) -> dict[str, Any] | None:
    membership = payload.get("my_chat_member") or {}
    private_chat = membership.get("chat") or {}
    if private_chat.get("type") == "private" and "id" in private_chat:
        return {"id": private_chat["id"]}
    for event_name in ("chat_join_request", "chat_member"):
        event = payload.get(event_name)
        if not isinstance(event, dict):
            continue
        if event_name == "chat_join_request":
            user = event.get("from")
        else:
            member = event.get("new_chat_member")
            user = member.get("user") if isinstance(member, dict) else None
        if isinstance(user, dict):
            return user
    message = payload.get("message")
    user = message.get("from") if isinstance(message, dict) else None
    if not isinstance(user, dict):
        callback = payload.get("callback_query")
        user = callback.get("from") if isinstance(callback, dict) else None
    return user if isinstance(user, dict) else None


def client_actor_id(payload: dict[str, Any]) -> int | None:
    user = telegram_user(payload)
    actor = user.get("id") if user else None
    return actor if isinstance(actor, int) and not isinstance(actor, bool) and actor > 0 else None
