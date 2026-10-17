from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from gramly_welcome import profile_photos, public_stats, view_reconcile, webhook_admin
from gramly_welcome.models import DashboardSnapshot

NOW = datetime(2026, 10, 18, 12, tzinfo=UTC)


def sources(now: datetime = NOW) -> dict[str, DashboardSnapshot]:
    today = now.astimezone(public_stats.MINSK).date()
    start = datetime.combine(today - timedelta(days=6), datetime.min.time(), public_stats.MINSK)
    rows = {
        key: DashboardSnapshot(key=key, collected_at=now - timedelta(minutes=i), payload={
            "period_start": start.isoformat(), "total": 6,
            "series": [{"date": today.isoformat(), "value": 2 + i}],
        }) for i, key in enumerate(public_stats.SNAPSHOTS)
    }
    rows[public_stats.SNAPSHOTS[2]].payload["totals"] = [
        {"kind": "channel", "status": "completed", "value": 3, "targets": 3},
        {"kind": "network", "status": "completed", "value": 2, "targets": 30},
        {"kind": "channel", "status": "partial", "value": 5},
        {"kind": "channel", "status": "failed", "value": 8},
    ]
    return rows


def data() -> dict[str, Any]:
    return public_stats.assemble(sources(), 7, 1234567, 18, NOW)


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(public_stats, "get_settings", lambda: SimpleNamespace(
        interface_bot_username="gramly_bot", view_bot_username="gramly_view_bot", interface_bot_token="123:test"))


def test_public_counts_are_global_and_completed_requests_not_targets() -> None:
    result = data()
    assert result["users"] == 7  # Not Hello users + View users.
    assert result["contacts"] == 1234567
    assert result["view_analyses"] == 5  # A network request is still one analysis.
    assert result["as_of"] == (NOW - timedelta(minutes=2)).isoformat()
    assert result["hello_new"] == [0, 0, 0, 0, 0, 0, 2]
    assert result["view_new"] == [0, 0, 0, 0, 0, 0, 3]
    assert result["dates"] == ["2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15",
                               "2026-10-16", "2026-10-17", "2026-10-18"]
    body = public_stats.caption(result)
    assert "1 234 567" in body and "14:58" in body
    assert len(body) < 1024 and "₽" not in body
    assert "Минск" not in body and "Контакт —" not in body
    assert body.count("<tg-emoji ") == body.count("</tg-emoji>") == 7
    assert 'emoji-id="5332587465788106352"' in body  # CubigatorEmoji from the news channel.
    assert 'emoji-id="5443038326535759644"' in body  # NewsEmoji.
    assert 'emoji-id="5429178965287782978"' in body  # CuteEmoji.


def test_caption_without_channel_premium_capability_has_no_ordinary_emoji() -> None:
    body = public_stats.caption(data(), premium=False)
    assert body.startswith("<b>Gramly — live-статистика</b>")
    assert "Пользователей Gramly" in body and "Данные на" in body
    assert "<tg-emoji" not in body and not any(char in body for char in "🐊💚💬🔎📈📣✅")
    assert "Минск" not in body and "Контакт —" not in body


@pytest.mark.parametrize("failure", ["missing", "old", "future", "yesterday", "unknown", "negative"])
def test_incomplete_or_stale_data_never_becomes_zero(failure: str) -> None:
    rows = sources()
    row = rows[public_stats.SNAPSHOTS[0]]
    if failure == "missing":
        rows.pop(row.key)
    elif failure == "old":
        row.collected_at = NOW - timedelta(seconds=601)
    elif failure == "future":
        row.collected_at = NOW + timedelta(seconds=1)
    elif failure == "yesterday":
        row.payload["period_start"] = (NOW - timedelta(days=7)).isoformat()
    elif failure == "unknown":
        row.payload["series"][0]["value"] = None
    else:
        row.payload["series"][0]["value"] = -1
    with pytest.raises((ValueError, KeyError)):
        public_stats.assemble(rows, 7, 100, 3, NOW)


def test_seven_calendar_days_follow_minsk_midnight() -> None:
    midnight = datetime(2026, 10, 17, 21, 1, tzinfo=UTC)
    result = public_stats.assemble(sources(midnight), 7, 100, 3, midnight)
    assert result["dates"][-1] == "2026-10-18"
    assert result["dates"][0] == "2026-10-12"


def test_graph_is_deterministic_and_zero_series_remains_a_valid_graph() -> None:
    result = data()
    assert public_stats.chart(result) == public_stats.chart({**result, "as_of": NOW.isoformat()})
    result.update(hello_new=[0] * 7, view_new=[0] * 7)
    with Image.open(BytesIO(public_stats.chart(result))) as image:
        assert image.size == (1100, 640)
        assert image.mode == "RGB"


async def test_first_send_records_marker_before_io_and_then_only_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = []
    async def save(_sessions: Any, old: Any, new: Any, **_kwargs: Any) -> bool:
        writes.append(new)
        return True
    monkeypatch.setattr(public_stats, "save_state", save)
    async def send(*_args: Any, **_kwargs: Any) -> Any:
        assert writes[-1]["status"] == "sending"
        return {"message_id": 901}
    request = AsyncMock(side_effect=send)
    monkeypatch.setattr(public_stats, "telegram", request)
    config = {"channel_id": -1001, "status": "ready"}
    await public_stats.deliver(None, AsyncMock(), config, data(), NOW)
    active = writes[-1]
    assert active["message_id"] == 901 and active["status"] == "active"
    request.side_effect = None
    await public_stats.deliver(None, AsyncMock(), active, data(), NOW)
    assert request.await_count == 1
    next_data = {**data(), "as_of": NOW.isoformat()}
    await public_stats.deliver(None, AsyncMock(), active, next_data, NOW)
    assert [call.args[1] for call in request.await_args_list] == ["sendPhoto", "editMessageCaption"]
    next_data["hello_new"] = [1] * 7
    await public_stats.deliver(None, AsyncMock(), active, next_data, NOW)
    assert request.await_args is not None
    assert request.await_args.args[1] == "editMessageMedia"
    assert request.await_args.args[2]["message_id"] == 901


async def test_new_counts_publish_even_when_oldest_source_time_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = []
    async def save(_sessions: Any, _old: Any, new: Any, **_kwargs: Any) -> bool:
        writes.append(new)
        return True
    request = AsyncMock(return_value={"message_id": 901})
    monkeypatch.setattr(public_stats, "save_state", save)
    monkeypatch.setattr(public_stats, "telegram", request)
    initial = data()
    await public_stats.deliver(None, AsyncMock(), {"channel_id": -1001}, initial, NOW)
    active = writes[-1]
    await public_stats.deliver(None, AsyncMock(), active, {**initial, "contacts": initial["contacts"] + 1}, NOW)
    assert request.await_args is not None
    assert request.await_args.args[1] == "editMessageCaption"
    assert writes[-1]["as_of"] == active["as_of"] and writes[-1]["content_hash"] != active["content_hash"]


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("error", ["timeout", "forbidden", "bad_request", "rate_limit", "unchanged"])
async def test_delivery_failures_preserve_single_message(monkeypatch: pytest.MonkeyPatch,
                                                       initial: bool, error: str) -> None:
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(public_stats, "save_state", save)
    failures = {
        "timeout": TimeoutError(), "forbidden": public_stats.TelegramError(403, "Forbidden"),
        "bad_request": public_stats.TelegramError(400, "message to edit not found"),
        "rate_limit": public_stats.TelegramError(429, "retry", retry_after=600),
        "unchanged": public_stats.TelegramError(400, "message is not modified"),
    }
    request = AsyncMock(side_effect=failures[error])
    monkeypatch.setattr(public_stats, "telegram", request)
    config = {"channel_id": -1001, "status": "ready" if initial else "active"}
    if not initial:
        config["message_id"] = 901
    await public_stats.deliver(None, AsyncMock(), config, data(), NOW)
    if error == "timeout" and not initial:
        save.assert_not_awaited()  # Retry the same edit next cycle.
    else:
        assert save.await_args is not None
        updated = save.await_args.args[2]
        if error == "timeout":
            assert updated["status"] == "uncertain" and save.await_args.kwargs["enabled"] is False
        elif error == "rate_limit":
            assert datetime.fromisoformat(updated["retry_at"]) == NOW + timedelta(seconds=600)
        elif error == "unchanged" and not initial:
            assert updated["message_id"] == 901 and updated["status"] == "active"
        else:
            assert updated["status"] == "paused" and save.await_args.kwargs["enabled"] is False
    if not initial:
        assert all(call.args[1] != "sendPhoto" for call in request.await_args_list)


async def test_known_rate_limit_and_failed_initial_claim_never_send(monkeypatch: pytest.MonkeyPatch) -> None:
    request = AsyncMock()
    monkeypatch.setattr(public_stats, "telegram", request)
    save = AsyncMock(return_value=False)
    monkeypatch.setattr(public_stats, "save_state", save)
    config = {"channel_id": -1001, "retry_at": (NOW + timedelta(minutes=1)).isoformat()}
    await public_stats.deliver(None, AsyncMock(), config, data(), NOW)
    save.assert_not_awaited()
    await public_stats.deliver(None, AsyncMock(), {"channel_id": -1001}, data(), NOW)
    request.assert_not_awaited()


@pytest.mark.parametrize("media", [None, b"original-graph-png"])
async def test_http_transport_encodes_media_and_json_without_sdk(media: bytes | None) -> None:
    requests = []
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 901}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await public_stats.telegram(client, "sendPhoto", {
            "caption": "Привет", "disable_notification": True,
            "reply_markup": public_stats.keyboard()}, media) == {"message_id": 901}
    assert len(requests) == 1
    if media:
        assert media in requests[0].content and b'"inline_keyboard"' in requests[0].content
        assert b'true' in requests[0].content
    else:
        assert requests[0].headers["content-type"] == "application/json"


async def test_http_transport_preserves_telegram_retry_after() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"ok": False, "error_code": 429,
            "description": "retry", "parameters": {"retry_after": 600}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(public_stats.TelegramError) as caught:
            await public_stats.telegram(client, "sendPhoto", {})
    assert caught.value.code == 429 and caught.value.retry_after == 600


async def test_http_info_logs_cannot_expose_bot_token(caplog: pytest.LogCaptureFixture) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 901}})
    with caplog.at_level(logging.INFO, logger="httpx"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await public_stats.telegram(client, "sendPhoto", {})
        assert logging.getLogger("httpx").level == logging.INFO
    assert "123:test" not in caplog.text


@pytest.mark.parametrize("module", [webhook_admin, view_reconcile])
@pytest.mark.parametrize("accepted", [True, False])
async def test_avatar_only_upload_returns_confirmed_result(module: Any, accepted: bool,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    avatar = tmp_path / "original.png"
    image = Image.new("RGB", (32, 32), "#11bb77")
    image.putpixel((0, 0), (255, 0, 0))
    image.save(avatar)
    original = avatar.read_bytes()
    monkeypatch.setattr(module, "Path", lambda _path: avatar)
    bot = AsyncMock()
    bot.__aenter__.return_value = bot
    bot.set_my_profile_photo.return_value = accepted
    monkeypatch.setattr(profile_photos, "Bot", lambda _token: bot)
    assert await module._set_profile_photo("123:test") is accepted
    bot.set_my_profile_photo.assert_awaited_once()
    assert bot.set_my_profile_photo.await_args is not None
    photo = bot.set_my_profile_photo.await_args.args[0].photo
    assert photo.filename.endswith(".jpg")
    with Image.open(BytesIO(photo.data)) as uploaded:
        assert uploaded.format == "JPEG" and uploaded.size == image.size
        pixel = uploaded.convert("RGB").getpixel((0, 0))
        assert isinstance(pixel, tuple) and pixel[0] > 200
    assert avatar.read_bytes() == original
    bot.set_webhook.assert_not_awaited()
    bot.set_my_commands.assert_not_awaited()


async def test_invalid_avatar_never_makes_a_telegram_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    avatar = tmp_path / "invalid.png"
    avatar.write_bytes(b"not-an-image")
    create_bot = AsyncMock()
    monkeypatch.setattr(profile_photos, "Bot", create_bot)
    assert not await profile_photos.set_profile_photo("123:test", avatar)
    assert not await profile_photos.set_profile_photo("123:test", tmp_path / "missing.png")
    create_bot.assert_not_called()
