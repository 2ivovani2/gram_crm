import pytest
from sqlalchemy.exc import DBAPIError

from gramly_welcome.telegram_errors import (
    database_failure_category,
    delivery_failure_scope,
    log_delivery_failure,
    normalize_bad_request,
)


class BadRequest(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class DriverError(Exception):
    sqlstate = ""


def test_normalizes_join_request_terminal_reasons() -> None:
    assert normalize_bad_request(BadRequest("Bad Request: HIDE_REQUESTER_MISSING")) == (
        "request_not_pending"
    )
    assert normalize_bad_request(BadRequest("Bad Request: USER_ALREADY_PARTICIPANT")) == (
        "user_already_participant"
    )
    assert normalize_bad_request(BadRequest("Bad Request: CHAT_ADMIN_REQUIRED")) == (
        "bot_missing_approve_permission"
    )


def test_normalized_error_does_not_leak_dynamic_identifiers() -> None:
    reason = normalize_bad_request(
        BadRequest("Bad Request: invalid user 1091178415 @private_username")
    )
    assert "1091178415" not in reason
    assert "private_username" not in reason


@pytest.mark.parametrize(("message", "reason"), [
    ("Bad Request: can't parse entities: offset 123 @private", "telegram_invalid_entities"),
    ("Bad Request: BUTTON_URL_INVALID", "telegram_invalid_keyboard"),
    ("Bad Request: wrong file identifier/HTTP URL specified", "telegram_invalid_media"),
    ("Bad Request: message text is empty", "telegram_invalid_text"),
    ("Bad Request: caption is too long", "telegram_invalid_text"),
    ("Bad Request: MEDIA_GROUPED_INVALID @private", "telegram_invalid_album"),
    ("Bad Request: can't use the media of the specified type in the album", "telegram_invalid_album"),
    ("Bad Request: failed to process video https://private/file", "telegram_media_processing_error"),
    ("Bad Request: file must be non-empty", "telegram_invalid_media"),
    ("Bad Request: VIDEO_CONTENT_TYPE_INVALID private", "telegram_invalid_media"),
    ("Bad Request: PHOTO_CONTENT_TYPE_INVALID private", "telegram_invalid_media"),
    ("Bad Request: IMAGE_PROCESS_FAILED private", "telegram_media_processing_error"),
    ("Bad Request: VIDEO_FILE_INVALID private", "telegram_media_processing_error"),
])
def test_outgoing_content_errors_are_not_customer_restrictions(message: str, reason: str) -> None:
    assert normalize_bad_request(BadRequest(message)) == reason
    assert delivery_failure_scope(reason) == "platform"


@pytest.mark.parametrize("reason", ["telegram_bad_request", "TelegramBadRequest", "unexpected_new_code"])
def test_unclassified_failures_are_not_blame_assigned(reason: str) -> None:
    assert delivery_failure_scope(reason) == "unknown"


def test_known_recipient_restrictions_remain_client_scoped() -> None:
    assert delivery_failure_scope("bot_blocked_by_user") == "client"
    assert delivery_failure_scope("invalid_bot_token") == "client"


def test_delivery_evidence_does_not_echo_unknown_payload(caplog: pytest.LogCaptureFixture) -> None:
    log_delivery_failure(operation_id=3, delivery_id=4, method="sendMessage",
                         reason="unrecognized @private secret")
    assert '"operation_id": 3' in caplog.text
    assert '"method": "sendMessage"' in caplog.text
    assert '"scope": "unknown"' in caplog.text
    assert "private" not in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(("operation", "method"), [("text", "sendMessage"), ("media_group", "sendMediaGroup"), ("photo", "sendPhoto")])
def test_compiler_operation_is_reported_as_telegram_method(operation: str, method: str, caplog: pytest.LogCaptureFixture) -> None:
    log_delivery_failure(operation_id=3, delivery_id=4, method=operation, reason="telegram_bad_request")
    assert f'"method": "{method}"' in caplog.text


def test_delivery_shape_logs_only_allowlisted_metadata(caplog: pytest.LogCaptureFixture) -> None:
    log_delivery_failure(operation_id=3, delivery_id=4, method="media_group", reason="telegram_bad_request",
        media=[{"media_type": "photo", "storage_key": "secret", "payload": {"caption": "private message"}},
               {"media_type": "video", "url": "https://private/file"}, {"media_type": {"token": "secret"}}],
        target_kind="join_request")
    assert '"media_count": 3' in caplog.text
    assert '"media_types": ["other", "photo", "video"]' in caplog.text
    assert '"target_kind": "join_request"' in caplog.text
    assert "private" not in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(("state", "category"), [
    ("57014", "query_cancelled"), ("55P03", "lock_unavailable"), ("40P01", "deadlock"),
    ("40001", "serialization_failure"), ("08006", "connection_error"),
    ("23505", "other_database_error"), ("secret SQL @private", "other_database_error"),
])
def test_database_failure_category_never_echoes_sql(state: str, category: str) -> None:
    original = DriverError("private provider message")
    original.sqlstate = state
    error = DBAPIError("secret SELECT", {"token": "secret"}, original, False)
    assert database_failure_category(error) == category


def test_database_failure_category_handles_wrapped_driver() -> None:
    driver = DriverError("private")
    driver.sqlstate = "57014"
    wrapper = Exception("private")
    wrapper.__cause__ = driver
    assert database_failure_category(DBAPIError("secret SQL", {}, wrapper, False)) == "query_cancelled"
    assert database_failure_category(ValueError("private")) == "not_database_error"


@pytest.mark.parametrize("message", ["USER_ID_INVALID", "PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN"])
def test_bad_request_recipient_codes_do_not_infer_blocking(message: str) -> None:
    reason = normalize_bad_request(BadRequest("Bad Request: " + message + " secret @private"))
    assert reason == "telegram_recipient_unavailable"
    assert delivery_failure_scope(reason) == "unknown"
