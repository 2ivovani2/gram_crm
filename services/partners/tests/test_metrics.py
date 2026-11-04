import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import QueuePool

from gramly_partners import metrics
from gramly_partners.config import Settings
from gramly_partners.db import build_engine
from gramly_partners.telegram import Telegram, TelegramError


def count(operation, status="success", family="partners_operation_duration_seconds"):
    return REGISTRY.get_sample_value(f"{family}_count", {"operation": operation, "status": status}) or 0


def pool(status):
    return REGISTRY.get_sample_value("partners_db_pool_connections", {"status": status}) or 0


def test_operation_labels_are_closed_and_never_include_caller_data():
    before = count("other", "other")
    metrics.observe_operation("private-owner-token-8675309", .1, "private-response-body")
    assert count("other", "other") == before + 1
    for operation in metrics.BUSINESS_OPERATIONS:
        before = count(operation)
        metrics.observe_operation(operation, .1)
        assert count(operation) == before + 1
    allowed = metrics.BUSINESS_OPERATIONS | metrics.TELEGRAM_OPERATIONS | {"other"}
    for family in metrics.OPERATION_DURATION.collect():
        for sample in family.samples:
            assert sample.labels["operation"] in allowed
            assert sample.labels["status"] in metrics.OPERATION_STATUSES
            assert set(sample.labels) <= {"operation", "status", "le"}


def test_sql_success_error_cleanup_and_pool_usage():
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=1)
    metrics.instrument_engine(engine)
    contexts = []
    event.listen(engine, "before_cursor_execute", lambda _c, _u, _s, _p, context, _m: contexts.append(context))
    success = count("select", family="partners_db_query_duration_seconds")
    error = count("select", "error", family="partners_db_query_duration_seconds")
    baseline = {status: pool(status) for status in ("checked_out", "idle", "overflow")}
    try:
        with engine.connect() as connection:
            assert pool("checked_out") == baseline["checked_out"] + 1
            assert connection.exec_driver_sql("select :value", {"value": "private-SQL-parameter"}).scalar() == "private-SQL-parameter"
            assert not hasattr(contexts[-1], "_partners_query_timer")
            with pytest.raises(DBAPIError):
                connection.exec_driver_sql("select * from private_missing_table_8675309")
            assert not hasattr(contexts[-1], "_partners_query_timer")
            assert connection.exec_driver_sql("select 1").scalar() == 1
            assert not hasattr(contexts[-1], "_partners_query_timer")
            with engine.connect():
                assert pool("checked_out") == baseline["checked_out"] + 2
                assert pool("overflow") == baseline["overflow"] + 1
        assert pool("checked_out") == baseline["checked_out"]
        assert pool("idle") == baseline["idle"] + 1
        assert count("select", family="partners_db_query_duration_seconds") == success + 2
        assert count("select", "error", family="partners_db_query_duration_seconds") == error + 1
        for family in metrics.DB_QUERY_DURATION.collect():
            for sample in family.samples:
                assert sample.labels["operation"] in metrics._SQL_OPERATIONS | {"other"}
                assert sample.labels["status"] in {"success", "error"}
                assert set(sample.labels) <= {"operation", "status", "le"}
        # Connection establishment failures can have no execution context or timer.
        metrics._query_error(SimpleNamespace(execution_context=None))
    finally:
        engine.dispose()


async def test_build_engine_registers_query_instrumentation_without_connecting():
    engine = build_engine(Settings())
    try:
        assert event.contains(engine.sync_engine, "before_cursor_execute", metrics._before_query)
        assert event.contains(engine.sync_engine, "after_cursor_execute", metrics._after_query)
        assert event.contains(engine.sync_engine, "handle_error", metrics._query_error)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("case,status,code,ambiguous", [
    ("connect_timeout", "timeout", "telegram_connect_timeout", False),
    ("read_timeout", "timeout_unknown", "telegram_transport", True),
    ("read_error", "unknown", "telegram_transport", True),
    ("server_error", "unknown", "telegram_unavailable", True),
    ("invalid_json", "unknown", "telegram_response", True),
    ("rate_limit", "rate_limited", "telegram_cooldown", False),
    ("forbidden", "error", "telegram_forbidden", False),
])
async def test_telegram_records_outcome_without_changing_error(case, status, code, ambiguous):
    calls = []
    def handler(request):
        calls.append(request)
        if case == "connect_timeout":
            raise httpx.ConnectTimeout("private URL or token", request=request)
        if case == "read_timeout":
            raise httpx.ReadTimeout("private URL or token", request=request)
        if case == "read_error":
            raise httpx.ReadError("private URL or token", request=request)
        if case == "invalid_json":
            return httpx.Response(200, content=b"private response")
        error = {"server_error": 500, "rate_limit": 429, "forbidden": 403}[case]
        return httpx.Response(error, json={"ok": False, "error_code": error,
                                          "parameters": {"retry_after": 17}})
    before = count("telegram.sendMessage", status)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TelegramError) as caught:
            await Telegram(client).call("private-token-8675309", "sendMessage", {"text": "private message"})
    assert caught.value.code == code and caught.value.ambiguous is ambiguous
    assert len(calls) == 1 and calls[0].extensions["timeout"]["read"] == 8
    if case == "rate_limit":
        assert caught.value.retry_after == 17
    assert count("telegram.sendMessage", status) == before + 1


@pytest.mark.parametrize("method,description,payload", [
    ("sendMessage", "custom emoji invalid", {"text": '<tg-emoji emoji-id="123">x</tg-emoji>'}),
    ("sendPhoto", "photo unavailable", {"photo": "https://private.test/image", "caption": "fallback"}),
])
async def test_telegram_fallback_is_one_logical_observation(method, description, payload):
    calls = []
    def handler(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        if len(calls) == 1:
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": description})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
    before = count(f"telegram.{method}")
    fallback_before = count("telegram.sendMessage")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await Telegram(client).call("private-token", method, payload) == {"message_id": 7}
    assert len(calls) == 2 and calls[1][0] == "sendMessage"
    assert count(f"telegram.{method}") == before + 1
    assert count("telegram.sendMessage") == fallback_before + int(method == "sendMessage")
    assert "tg-emoji" not in calls[1][1]["text"]


@pytest.mark.parametrize("method,status", [("sendMessage", "cancelled_unknown"), ("getMe", "cancelled")])
async def test_cancellation_propagates_and_is_recorded(method, status):
    async def handler(_request):
        raise asyncio.CancelledError
    before = count(f"telegram.{method}", status)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(asyncio.CancelledError):
            await Telegram(client).call("private-token", method)
    assert count(f"telegram.{method}", status) == before + 1
