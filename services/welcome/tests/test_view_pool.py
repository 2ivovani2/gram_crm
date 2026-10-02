from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet

from gramly_welcome import view_pool
from gramly_welcome.config import Settings
from gramly_welcome.models import ViewPoolAlert, ViewPoolAlertRecipient
from gramly_welcome.view_pool import MAX_SESSION_BYTES, ViewPoolError, validate_session_file
from gramly_welcome.view_private import _joined_channel, parse_invites
from gramly_welcome.view_reports import (
    ReportPoint,
    ViewReport,
    network_period,
    network_summary_value,
    render_network_png,
    render_report_png,
)


def test_private_invites_are_deduplicated_without_accepting_arbitrary_urls() -> None:
    assert parse_invites(
        "https://t.me/+UJFJMzqE5glhZWRi t.me/joinchat/UJFJMzqE5glhZWRi "
        "https://example.org/+UJFJMzqE5glhZWRi"
    ) == ["UJFJMzqE5glhZWRi"]


def test_invite_join_unwraps_telethon_145_result() -> None:
    broadcast = SimpleNamespace(broadcast=True)
    group = SimpleNamespace(broadcast=False)
    updates = SimpleNamespace(chats=[group, broadcast])
    assert _joined_channel(SimpleNamespace(updates=updates)) is broadcast
    assert _joined_channel(updates) is broadcast
    assert _joined_channel(SimpleNamespace(updates=SimpleNamespace(chats=[]))) is None


def test_session_upload_rejects_non_telethon_sqlite_and_oversize(tmp_path: Path) -> None:
    with pytest.raises(ViewPoolError):
        validate_session_file(b"not sqlite")
    with pytest.raises(ViewPoolError):
        validate_session_file(b"SQLite format 3\x00" + b"x" * MAX_SESSION_BYTES)
    path = tmp_path / "other.session"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated (id integer)")
    with pytest.raises(ViewPoolError, match="Telethon"):
        validate_session_file(path.read_bytes())


def test_session_upload_accepts_intact_telethon_schema(tmp_path: Path) -> None:
    path = tmp_path / "account.session"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE version (version integer)")
        db.execute("CREATE TABLE sessions (dc_id integer, server_address text, port integer, auth_key blob, takeout_id integer)")
    validate_session_file(path.read_bytes())


def test_report_image_contains_a_real_png_with_measured_points() -> None:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    report = ViewReport(
        title="Закрытый канал с очень длинным названием и аналитикой",
        subscribers=12345,
        observed_at=now,
        points=(ReportPoint(now, 12000), ReportPoint(now, 12345)),
        views_24h=1200,
        er24=9.72,
    )
    output = render_report_png(report)
    assert output.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(output) > 10_000


def test_report_image_handles_hidden_subscriber_count() -> None:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    report = ViewReport(
        title="Закрытый канал", subscribers=None, observed_at=now,
        points=(), views_24h=None, er24=None,
    )
    assert render_report_png(report).startswith(b"\x89PNG\r\n\x1a\n")


def test_network_image_keeps_twenty_channel_total_but_mobile_size() -> None:
    from io import BytesIO

    from PIL import Image

    now = datetime(2026, 9, 26, tzinfo=UTC)
    reports = [ViewReport(
        title=f"Канал {index}", subscribers=100 if index % 2 else None,
        observed_at=now, points=(), views_24h=None, er24=None,
    ) for index in range(20)]
    for metric in ("summary", "subscribers", "growth", "views", "er", "mentions"):
        with Image.open(BytesIO(render_network_png(reports, metric))) as image:
            assert image.width == 1200
            assert 800 <= image.height < 1000
    with pytest.raises(ValueError, match="unknown network metric"):
        # Deliberately exercise a value outside the static metric type.
        render_network_png(reports, "invalid")  # type: ignore[arg-type]


def test_network_views_sum_channel_reach_and_er_uses_same_subscribers() -> None:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    reports = [
        ViewReport(title="A", subscribers=100, observed_at=now, points=(),
                   views_24h=100, er24=100, views_samples_24h=1, channel_id=1),
        ViewReport(title="B", subscribers=1000, observed_at=now, points=(),
                   views_24h=1000, er24=100, views_samples_24h=9, channel_id=2),
    ]
    assert network_summary_value(reports, "views") == 1100
    assert network_summary_value(reports, "er") == 100
    assert network_summary_value(reports, "subscribers") == 1100
    assert network_summary_value([reports[0], ViewReport(
        title="C", subscribers=50, observed_at=now, points=(), views_24h=None, er24=None,
    )], "views") == 100  # partial coverage is shown with its channel count


def test_network_screenshot_arithmetic_and_partial_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import ImageDraw

    now = datetime(2026, 9, 29, tzinfo=UTC)
    reports = [ViewReport(
        title=f"Канал {index}", subscribers=10_000 if index < 9 else 89_461,
        observed_at=now, points=(),
        views_24h=500 if index < 9 else 761,
        views_48h=550 if index < 9 else 834,
        views_72h=850 if index < 9 else 1345,
        er24=None,
        views_samples_24h=1, views_samples_48h=1, views_samples_72h=1,
        channel_id=index + 1,
    ) for index in range(10)]
    assert network_summary_value(reports, "subscribers") == 179_461
    assert [(network_period(reports, hours).views, network_period(reports, hours).er)
            for hours in (24, 48, 72)] == [(5261, 2.93), (5784, 3.22), (8995, 5.01)]
    assert network_period(reports + [ViewReport(
        title="Без замера", subscribers=10_307, observed_at=now, points=(),
        views_24h=None, er24=None, channel_id=11,
    )], 24).channels == 10
    assert network_period([], 24).views is None

    drawn: list[str] = []
    original = ImageDraw.ImageDraw.text

    def record(draw: ImageDraw.ImageDraw, xy: tuple[int, int], value: str, **kwargs: Any) -> None:
        drawn.append(value)
        original(draw, xy, value, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    render_network_png(reports, "views")
    assert "5 261" in drawn
    assert any("48 ч · 5 784" in value and "72 ч · 8 995" in value for value in drawn)
    drawn.clear()
    render_network_png(reports, "er")
    assert "2.93%" in drawn
    assert any("48 ч · 3.22%" in value and "72 ч · 5.01%" in value for value in drawn)


@pytest.mark.asyncio
async def test_pool_blocks_two_accounts_and_opens_at_three(monkeypatch: pytest.MonkeyPatch) -> None:
    async def count_two() -> int:
        return 2
    async def count_three() -> int:
        return 3
    monkeypatch.setattr(view_pool, "get_settings", lambda: Settings(view_mtproto_api_id=1, view_mtproto_api_hash="test"))
    monkeypatch.setattr(view_pool, "healthy_count", count_two)
    assert not await view_pool.analytics_available()
    monkeypatch.setattr(view_pool, "healthy_count", count_three)
    assert await view_pool.analytics_available()


@pytest.mark.asyncio
async def test_pool_alert_retries_only_failed_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = ViewPoolAlert(id=1, below_threshold=False, last_notified_at=None)
    recipients = [
        ViewPoolAlertRecipient(owner_id=1, last_notified_event_at=None),
        ViewPoolAlertRecipient(owner_id=2, last_notified_event_at=None),
    ]
    sent: list[int] = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Session:
            return self

        async def get(self, model: object, key: int, **_kwargs: object) -> object:
            if model is ViewPoolAlert:
                return alert
            return next((row for row in recipients if row.owner_id == key), None)

        async def execute(self, _statement: object) -> SimpleNamespace:
            due = [(row, row.owner_id + 100) for row in recipients
                   if row.last_notified_event_at != alert.last_notified_at and row.claim_until is None]
            return SimpleNamespace(all=lambda: due)

    async def count() -> int:
        return 2

    async def send(chat_id: int, _text: str, **_kwargs: object) -> None:
        sent.append(chat_id)
        if chat_id == 102 and sent.count(102) == 1:
            raise RuntimeError("temporary Telegram failure")

    monkeypatch.setattr(view_pool, "session_factory", Session)
    monkeypatch.setattr(view_pool, "healthy_count", count)
    monkeypatch.setattr(view_pool, "get_settings", lambda: Settings(view_mtproto_api_id=1, view_mtproto_api_hash="test"))
    monkeypatch.setattr("gramly_welcome.view_bot._send", send)
    await view_pool.refresh_pool_alert()
    await view_pool.refresh_pool_alert()
    assert sent == [101, 102, 102]
    assert recipients[0].last_notified_event_at == alert.last_notified_at
    assert recipients[1].last_notified_event_at == alert.last_notified_at


def test_session_blob_is_encrypted_and_roundtrips(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    key = Fernet.generate_key().decode()
    monkeypatch.setattr(view_pool, "get_settings", lambda: Settings(token_encryption_keys=json.dumps({"1": key})))
    raw = b"SQLite format 3\x00" + b"private credential"
    ciphertext = view_pool.seal_session(raw)
    assert "private credential" not in ciphertext
    assert view_pool.open_session(ciphertext) == raw
