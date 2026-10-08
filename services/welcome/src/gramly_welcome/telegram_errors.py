from __future__ import annotations

import json
import logging
from typing import Any

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from sqlalchemy.exc import DBAPIError

CLIENT_FAILURES = {
    "invalid_bot_token", "bot_blocked_by_user", "join_request_window_expired", "join_request_already_processed",
    "temporary_address_unavailable", "write_access_unavailable", "bot_missing_approve_permission",
    "chat_not_found", "request_not_pending", "media_too_large", "bot_or_channel_inactive",
}
UNKNOWN_FAILURES = {"telegram_bad_request", "TelegramForbiddenError", "TelegramBadRequest",
                    "telegram_recipient_unavailable"}
PLATFORM_FAILURES = {
    "object_storage_error", "token_decryption_error", "telegram_temporary_error",
    "operation_context_missing", "delivery_context_missing", "internal_error",
    "telegram_invalid_entities", "telegram_invalid_keyboard", "telegram_invalid_media",
    "telegram_invalid_text", "telegram_429",
    "telegram_invalid_album", "telegram_media_processing_error",
}
DELIVERY_METHODS = {
    "sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendDocument", "sendAudio",
    "sendVoice", "sendVideoNote", "sendSticker", "sendMediaGroup", "sendContact", "sendLocation",
    "sendVenue", "sendPoll", "sendDice", "copyMessage",
}
OPERATION_METHODS = {
    "text": "sendMessage", "photo": "sendPhoto", "video": "sendVideo", "animation": "sendAnimation",
    "document": "sendDocument", "audio": "sendAudio", "voice": "sendVoice", "video_note": "sendVideoNote",
    "sticker": "sendSticker", "media_group": "sendMediaGroup", "contact": "sendContact",
    "location": "sendLocation", "venue": "sendVenue", "poll": "sendPoll", "dice": "sendDice",
}


def log_delivery_failure(*, operation_id: int, delivery_id: int, method: str, reason: str,
                         media: list[dict[str, Any]] | None = None, target_kind: str = "unknown") -> None:
    known = CLIENT_FAILURES | PLATFORM_FAILURES | UNKNOWN_FAILURES
    method = OPERATION_METHODS.get(method, method)
    logging.getLogger(__name__).warning(json.dumps({
        "event": "delivery_operation_failed", "operation_id": operation_id, "delivery_id": delivery_id,
        "method": method if method in DELIVERY_METHODS else "other",
        "reason": reason if reason in known else "other", "scope": delivery_failure_scope(reason),
        "media_count": len(media or []),
        "media_types": sorted({item.get("media_type") if isinstance(item.get("media_type"), str)
                                and item.get("media_type") in OPERATION_METHODS
                                else "other" for item in media or []}),
        "target_kind": target_kind if target_kind in {"private", "join_request"} else "unknown",
    }))


def database_failure_category(exc: Exception) -> str:
    """Classify driver SQLSTATE without logging SQL, parameters or provider text."""
    if not isinstance(exc, DBAPIError):
        return "not_database_error"
    categories = {"57014": "query_cancelled", "55P03": "lock_unavailable", "40P01": "deadlock",
                  "40001": "serialization_failure"}
    for driver_error in (exc.orig, getattr(exc.orig, "__cause__", None)):
        state = getattr(driver_error, "sqlstate", None) or getattr(driver_error, "pgcode", None)
        if isinstance(state, str) and state in categories:
            return categories[state]
        if isinstance(state, str) and len(state) == 5 and state.startswith("08"):
            return "connection_error"
    return "other_database_error"


def delivery_failure_scope(reason: str) -> str:
    if reason in CLIENT_FAILURES:
        return "client"
    if reason in PLATFORM_FAILURES:
        return "platform"
    return "unknown"


def count_delivery_failure(reason: str) -> None:
    from .metrics import DELIVERY_FAILURE_REASONS
    scope = delivery_failure_scope(reason)
    known = CLIENT_FAILURES | PLATFORM_FAILURES | UNKNOWN_FAILURES
    DELIVERY_FAILURE_REASONS.labels(reason if reason in known else "other", scope).inc()


def normalize_delivery_error(exc: Exception, *, temporary: bool = False, expired: bool = False,
                             request_closed: bool = False) -> str:
    """Only known, bounded reason codes; never store provider text or PII."""
    if isinstance(exc, TelegramUnauthorizedError):
        return "invalid_bot_token"
    if type(exc).__name__ == "TokenDecryptionError":
        return "token_decryption_error"
    if type(exc).__name__ == "MediaTooLargeError":
        return "media_too_large"
    if expired:
        return "join_request_window_expired"
    if temporary and request_closed:
        return "join_request_already_processed"
    if isinstance(exc, TelegramRetryAfter):
        return "telegram_429"
    reason = normalize_bad_request(exc)
    if reason != "telegram_bad_request":
        return reason
    if isinstance(exc, TelegramForbiddenError):
        return "temporary_address_unavailable" if temporary else "write_access_unavailable"
    if isinstance(exc, (TimeoutError, OSError, TelegramNetworkError, TelegramServerError)):
        return "telegram_temporary_error"
    return "telegram_bad_request" if isinstance(exc, TelegramBadRequest) else "internal_error"


def normalize_bad_request(exc: Exception) -> str:
    """Return a stable, non-PII reason for a Telegram Bad Request."""
    message = str(getattr(exc, "message", "") or exc).casefold()
    known_reasons = (
        ("user_already_participant", ("user_already_participant", "already a participant")),
        ("request_not_pending", ("hide_requester_missing", "request not found")),
        ("bot_missing_approve_permission", ("chat_admin_required", "not enough rights")),
        ("bot_blocked_by_user", ("bot was blocked",)),
        ("chat_not_found", ("chat not found",)),
        ("telegram_invalid_entities", ("can't parse entities", "can't find end of the entity",
                                       "entity bounds", "entity offset")),
        ("telegram_invalid_keyboard", ("button_url_invalid", "button_data_invalid",
                                       "reply markup is too long", "can't parse reply keyboard markup",
                                       "inline keyboard expected", "text buttons are unallowed")),
        ("telegram_invalid_album", ("media_grouped_invalid", "can't parse inputmedia",
                                    "can't parse media json object", "there are no media in the request",
                                    "can't use the media of the specified type in the album",
                                    "can't be used in album", "type of file mismatch")),
        ("telegram_media_processing_error", ("failed to process video", "failed to process photo",
                                             "image_process_failed", "video_file_invalid")),
        ("telegram_recipient_unavailable", ("user_id_invalid", "peer_id_invalid", "chat_write_forbidden")),
        ("telegram_invalid_media", ("wrong file identifier", "wrong remote file identifier",
                                    "failed to get http url content", "media_empty", "photo_invalid_dimensions",
                                    "file must be non-empty", "photo_content_type_invalid",
                                    "video_content_type_invalid", "wrong type of the web page content")),
        ("telegram_invalid_text", ("message text is empty", "message is too long", "caption is too long")),
    )
    for reason, markers in known_reasons:
        if any(marker in message for marker in markers):
            return reason

    return "telegram_bad_request"
