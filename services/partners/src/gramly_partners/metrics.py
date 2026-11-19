import threading
import time
import weakref
from functools import partial

from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy import event
from sqlalchemy.engine import Engine

WEBHOOK_REQUESTS = Counter(
    "partners_webhook_requests_total", "Completed webhook HTTP responses", ["kind", "status"],
)


OWNER_RESPONSE = Histogram(
    "partners_owner_response_latency_seconds", "Owner event to confirmed screen delivery", ["status"],
    buckets=(.05, .1, .25, .5, 1, 2, 3, 5, 10, 30, 60),
)
LOOP_HEARTBEAT = Gauge("partners_worker_loop_heartbeat_seconds", "Last worker lane progress", ["role"])
DELIVERY_LAG = Histogram(
    "partners_delivery_schedule_lag_seconds", "Required video delivery confirmation after scheduled time", ["status"],
    buckets=(.1, .25, .5, 1, 2, 3, 5, 10, 30, 60, 120, 300),
)

CIRCLES_RESPONSE = Histogram(
    "partners_circles_response_seconds", "Circles accepted event to confirmed Telegram response",
    ["kind", "status", "path"], buckets=(.05, .1, .25, .5, .7, 1, 1.5, 2, 3, 5, 10, 30, 60),
)
MEDIA_CACHE = Counter("partners_telegram_media_cache_total", "Telegram media cache outcomes", ["kind", "result"])
STORAGE_DOWNLOAD = Histogram(
    "partners_storage_download_seconds", "Bounded media download time", ["status"],
    buckets=(.01, .05, .1, .25, .5, 1, 2, 5, 10, 15),
)

# Logical operations share one bounded family, including Telegram's fallback attempts.
BUSINESS_OPERATIONS = frozenset({"owner", "onboard", "configure", "detach", "client", "payment", "media", "reply"})
TELEGRAM_OPERATIONS = frozenset(f"telegram.{method}" for method in (
    "getMe", "getWebhookInfo", "setWebhook", "deleteWebhook", "setMyCommands", "setChatMenuButton",
    "getCustomEmojiStickers", "getChatMember", "sendMessage", "sendPhoto", "editMessageMedia", "sendVideoNote",
    "editMessageText", "deleteMessage", "answerCallbackQuery", "answerPreCheckoutQuery",
    "createInvoiceLink", "getStarTransactions", "refundStarPayment",
))
OPERATION_STATUSES = frozenset({"success", "error", "timeout", "rate_limited", "unknown", "timeout_unknown",
                                "cancelled", "cancelled_unknown", "other"})
OPERATION_DURATION = Histogram(
    "partners_operation_duration_seconds", "Logical business or Telegram operation completion time",
    ["operation", "status"], buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2, 3, 5, 10, 30, 60, 120, 300),
)
DB_QUERY_DURATION = Histogram(
    "partners_db_query_duration_seconds", "SQL execution time without statement or parameter labels",
    ["operation", "status"], buckets=(.001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10),
)
DB_ACQUIRE = Histogram(
    "partners_db_acquire_seconds", "Database pool acquisition including connection establishment", ["status"],
    buckets=(.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5),
)
DB_POOL_CONNECTIONS = Gauge("partners_db_pool_connections", "Current process database pool connections", ["status"])
_SQL_OPERATIONS = frozenset({"select", "insert", "update", "delete", "merge", "create", "alter", "drop"})
_engines: weakref.WeakSet[Engine] = weakref.WeakSet()
_pool_lock = threading.Lock()


def observe_operation(operation: str, seconds: float, status: str = "success") -> None:
    operation = operation if operation in BUSINESS_OPERATIONS or operation in TELEGRAM_OPERATIONS else "other"
    status = status if status in OPERATION_STATUSES else "other"
    OPERATION_DURATION.labels(operation=operation, status=status).observe(max(0, seconds))


def _pool_connections(method: str) -> int:
    with _pool_lock:
        return sum(max(0, getattr(engine.pool, method)()) for engine in _engines)


for _status, _method in (("checked_out", "checkedout"), ("idle", "checkedin"), ("overflow", "overflow")):
    DB_POOL_CONNECTIONS.labels(status=_status).set_function(partial(_pool_connections, _method))


def _before_query(_connection, _cursor, statement, _parameters, context, _executemany):
    words = statement.lstrip().split(maxsplit=1)
    operation = words[0].lower() if words else "other"
    context._partners_query_timer = (time.perf_counter(), operation if operation in _SQL_OPERATIONS else "other")


def _finish_query(context, status: str) -> None:
    timer = getattr(context, "_partners_query_timer", None)
    if timer is not None:
        del context._partners_query_timer
        started, operation = timer
        DB_QUERY_DURATION.labels(operation=operation, status=status).observe(max(0, time.perf_counter() - started))


def _after_query(_connection, _cursor, _statement, _parameters, context, _executemany):
    _finish_query(context, "success")


def _query_error(exception_context):
    _finish_query(exception_context.execution_context, "error")


def instrument_engine(engine) -> None:
    with _pool_lock:
        _engines.add(engine)
    event.listen(engine, "before_cursor_execute", _before_query)
    event.listen(engine, "after_cursor_execute", _after_query)
    event.listen(engine, "handle_error", _query_error)
