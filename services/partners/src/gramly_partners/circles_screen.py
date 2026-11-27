"""Render one interactive Telegram message per Circles customer."""

import json
from secrets import token_urlsafe

from sqlalchemy import select

from .circles_models import Customer
from .models import Outbox
from .payments import enqueue

IN_PROGRESS = ("pending", "processing")
SCREEN_EDITS = {"text": "editMessageText", "photo": "editMessageMedia"}


def version_markup(markup, version):
    for row in markup.get("inline_keyboard", ()):
        for button in row:
            if "callback_data" in button:
                data = f"{button['callback_data']}~{version}"
                if len(data.encode()) > 64:
                    raise ValueError("Circles callback exceeds Telegram's byte limit")
                button["callback_data"] = data
    return markup


def enqueue_screen(session, keyring, chat_id, method, payload):
    request = session.info["circles_screen"]
    version = token_urlsafe(6)
    version_markup(payload.setdefault("reply_markup", {"inline_keyboard": []}), version)
    metadata = {"customer_id": request["customer"].id, "version": version, "send_method": method,
                "force_send": request["force_send"], "inline_only": True,
                "started_at": session.info.get("owner_operation_started_at")}
    if request.get("random_operation"):
        metadata["random_operation"] = request["random_operation"]
    for key in ("trial_offer", "trial_video_message_id"):
        if key in request:
            metadata[key] = request[key]
    row = Outbox(chat_id=chat_id, method=method,
                 payload_ciphertext=keyring.encrypt(json.dumps({**payload, "_circles_screen": metadata})))
    session.add(row)
    request["row"] = row


async def screen_customer(session, settings, chat_id, metadata, *, lock=False):
    query = select(Customer).where(Customer.id == metadata["customer_id"], Customer.telegram_id == chat_id,
                                  Customer.is_test == (settings.payment_environment == "test"))
    from .interface_transport import activated
    user = await session.scalar(query.with_for_update() if lock else query)
    return user if user is None or activated(settings, user) else None


def prepare_screen(state, payload, metadata):
    send_method = metadata["send_method"]
    kind = {"sendMessage": "text", "sendPhoto": "photo", "sendVideoNote": "video"}[send_method]
    if "keyboard" in payload.get("reply_markup", {}):
        kind = "welcome"
    protected = bool(payload.get("protect_content")) or kind == "video"
    if (state.get("message_id") and not metadata.get("force_send")
            and (not protected or state.get("protected"))
            and (kind == "text" and state.get("kind") == "text"
                 or kind == "photo" and state.get("kind") in {"text", "photo"})):
        payload.pop("protect_content", None)
        payload["message_id"] = state["message_id"]
        return SCREEN_EDITS[kind], kind, bool(state.get("protected"))
    return send_method, kind, protected


async def finish_screen(session, keyring, user, row_id, metadata, message_id, kind, protected):
    state = user.screen
    old_id = state.get("message_id")
    if old_id and old_id != message_id and old_id != metadata.get("trial_video_message_id"):
        enqueue(session, keyring, None, user.telegram_id, "deleteMessage",
                {"chat_id": user.telegram_id, "message_id": old_id, "_circles_cleanup": True})
    if not metadata.get("trial_offer") and (trial_video := state.get("trial_video_message_id")):
        enqueue(session, keyring, None, user.telegram_id, "deleteMessage",
                {"chat_id": user.telegram_id, "message_id": trial_video, "_circles_cleanup": True})
        state = {k: v for k, v in state.items() if k != "trial_video_message_id"}

    # Already queued screens may still carry cleanup for legacy reply buttons.
    inputs = [metadata.get("input_id")]
    pending = state.get("pending", {})
    if pending.get("id") == row_id:
        inputs.extend(pending.get("extra_inputs", []))
        pending = {}
    for input_id in dict.fromkeys(inputs):
        if type(input_id) is int and input_id != message_id:
            enqueue(session, keyring, None, user.telegram_id, "deleteMessage",
                    {"chat_id": user.telegram_id, "message_id": input_id})
    state = {**state, "message_id": message_id, "kind": kind, "protected": protected,
             "version": metadata["version"], "pending": pending}
    if not metadata.get("trial_offer"):
        state.pop("trial_offer_markup", None)
    if metadata.get("inline_only") and not state.get("reply_keyboard_removed"):
        attempt = state.get("reply_keyboard_remove_id")
        status = await session.scalar(select(Outbox.status).where(Outbox.id == attempt)) if attempt else None
        if not attempt or status in {"dead", "cancelled"}:
            # Telegram requires a separate message to remove the old reply keyboard.
            removal = Outbox(chat_id=user.telegram_id, method="sendMessage", payload_ciphertext=keyring.encrypt(json.dumps({
                "chat_id": user.telegram_id, "text": "Меню теперь в сообщении бота.",
                "reply_markup": {"remove_keyboard": True}, "_circles_keyboard_remove": {"customer_id": user.id},
            })))
            session.add(removal)
            await session.flush()
            state["reply_keyboard_remove_id"] = removal.id
    user.screen = state


def finish_keyboard_remove(session, keyring, user, row_id, message_id):
    if user.screen.get("reply_keyboard_remove_id") != row_id:
        return
    state = {**user.screen, "reply_keyboard_removed": True}
    state.pop("reply_keyboard_remove_id", None)
    user.screen = state
    enqueue(session, keyring, None, user.telegram_id, "deleteMessage",
            {"chat_id": user.telegram_id, "message_id": message_id})
