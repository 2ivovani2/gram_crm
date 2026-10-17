from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from gramly_welcome.config import Settings
from gramly_welcome.models import ViewChannelSnapshot, ViewCollectionRun, ViewPostObservation
from gramly_welcome.view_bot import (
    _channel_card,
    _rank_posts,
    _report_keyboard,
    _styled_markup,
    attribution,
    parse_channels,
    parse_message_targets,
    parse_targets,
)
from gramly_welcome.view_metrics import ViewWindows, measured_windows


def test_channel_parser_deduplicates_public_channels_and_post_links() -> None:
    assert parse_channels("@Durov https://t.me/durov/123 @BotNews t.me/botnews") == ["Durov", "BotNews"]
    assert parse_channels("https://t.me/+private https://example.org/durov") == []
    assert parse_channels("https://t.me/joinchat/UJFJMzqE5glhZWRi") == []


def test_forwarded_hidden_links_and_utf16_offsets_keep_all_channels() -> None:
    text = "🐊 " + "\n".join(f"{index}. Канал {index}" for index in range(1, 15)) + "\nРеклама: @admanager"
    entities = []
    for index in range(1, 15):
        label = f"Канал {index}"
        offset = len(text[:text.index(label)].encode("utf-16-le")) // 2
        entities.append({
            "type": "text_link", "offset": offset, "length": len(label),
            "url": f"https://t.me/channel{index}",
        })
    assert parse_message_targets({"text": text, "entities": entities}) == [
        f"https://t.me/channel{index}" for index in range(1, 15)
    ]
    assert parse_message_targets({"caption": "Канал", "caption_entities": [
        {"type": "text_link", "offset": 0, "length": 5, "url": "https://t.me/+UJFJMzqE5glhZWRi"},
    ]}) == ["https://t.me/+UJFJMzqE5glhZWRi"]


def test_target_parser_preserves_order_and_never_truncates_or_accepts_foreign_domain() -> None:
    text = " ".join(f"https://t.me/channel{index}" for index in range(1, 22))
    assert len(parse_targets(text)) == 21
    assert parse_message_targets({"text": "Проверка", "entities": [
        {"type": "text_link", "offset": 0, "length": 8, "url": "https://example.com/?next=t.me/channel1"},
    ]}) == []


@pytest.mark.asyncio
async def test_batch_limit_reports_skipped_links_and_preserves_valid_results(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    send = AsyncMock()
    lookup = AsyncMock(side_effect=[
        (-100000 - (1 if index == 2 else index), f"channel{index}", f"Канал {index}", 100, datetime(2026, 9, 28, tzinfo=UTC))
        for index in range(1, 21)
    ])

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_reserve_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_public_channel_data", lookup)
    monkeypatch.setattr(view_bot, "_send", send)
    batch_summary = AsyncMock()
    monkeypatch.setattr(view_bot, "_send_batch_summary", batch_summary)
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "measured_windows", AsyncMock(return_value=ViewWindows(None, None, None, None, None)))
    monkeypatch.setattr(view_bot, "_post_views", AsyncMock(return_value=None))
    monkeypatch.setattr(view_bot, "lease_account", lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    await view_bot._analyze(42, 7, " ".join(f"https://t.me/channel{index}" for index in range(1, 22)))
    assert lookup.await_count == 20
    assert "Проверяю 20 каналов" in send.call_args_list[0].args[1]
    batch_summary.assert_awaited_once()
    assert batch_summary.await_args is not None
    assert len(batch_summary.await_args.args[2]) == 19
    assert batch_summary.await_args.kwargs["overflow"] == 1
    assert len(send.call_args_list) == 1  # no separate card or error for each link


@pytest.mark.asyncio
async def test_single_analysis_returns_text_without_automatic_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    image = AsyncMock()
    detail = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_reserve_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_public_channel_data", AsyncMock(return_value=(
        -10042, "channel1", "Канал", 1000, datetime(2026, 9, 28, tzinfo=UTC),
    )))
    monkeypatch.setattr(view_bot, "_collect_public_if_needed", AsyncMock())
    monkeypatch.setattr(view_bot, "_send_report_image", image)
    monkeypatch.setattr(view_bot, "_send_channel_detail", detail)
    monkeypatch.setattr(view_bot, "_send", send)
    assert await view_bot._analyze(42, 7, "https://t.me/channel1") == [-10042]
    detail.assert_awaited_once_with(42, 7, -10042)
    image.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_action", ["network_picture", "collection_name", "cpm:-10042", "collection_add:1"])
async def test_channel_link_starts_analysis_from_any_text_state(
    monkeypatch: pytest.MonkeyPatch, pending_action: str,
) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> SimpleNamespace:
            return SimpleNamespace(pending_action=pending_action)

    analyze = AsyncMock(return_value=[-10042])
    clear = AsyncMock()
    promo = AsyncMock()
    cpm = AsyncMock(return_value=False)
    adding = pending_action.startswith("collection_add:")
    collection = AsyncMock(return_value=adding)
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "owner_from_telegram", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(view_bot, "_gate", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_analyze", analyze)
    monkeypatch.setattr(view_bot, "_clear_pending_action", clear)
    monkeypatch.setattr(view_bot, "_send_hello_promo", promo)
    monkeypatch.setattr(view_bot, "_handle_cpm_text", cpm)
    monkeypatch.setattr(view_bot, "_handle_collection_text", collection)
    await view_bot.process_view_update({"message": {
        "from": {"id": 42, "is_bot": False, "first_name": "Test"},
        "chat": {"id": 42},
        "text": "https://t.me/channel1",
    }})
    if adding:
        collection.assert_awaited_once_with(42, 7, "https://t.me/channel1")
        analyze.assert_not_awaited()
        clear.assert_not_awaited()
        promo.assert_not_awaited()
        cpm.assert_not_awaited()
        return
    clear.assert_awaited_once_with(7)
    analyze.assert_awaited_once_with(42, 7, "https://t.me/channel1")
    promo.assert_awaited_once_with(42)
    cpm.assert_not_awaited()
    collection.assert_not_awaited()


@pytest.mark.asyncio
async def test_hello_promo_follows_only_successful_user_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> SimpleNamespace:
            return SimpleNamespace(pending_action="")

    analyze = AsyncMock(side_effect=[[-1001, -1002], [], [-1001]])
    promo = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "owner_from_telegram", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(view_bot, "_gate", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_analyze", analyze)
    monkeypatch.setattr(view_bot, "_send_hello_promo", promo)
    monkeypatch.setattr(view_bot, "_clear_pending_action", AsyncMock())
    monkeypatch.setattr(view_bot, "_handle_collection_text", AsyncMock(return_value=False))
    monkeypatch.setattr(view_bot, "_handle_cpm_text", AsyncMock(return_value=False))
    for text in ("https://t.me/channel1 https://t.me/channel2", "bad link", "https://t.me/channel1"):
        await view_bot.process_view_update({"message": {
            "from": {"id": 42, "is_bot": False, "first_name": "Test"},
            "chat": {"id": 42}, "text": text,
        }})
    assert promo.await_count == 2
    assert analyze.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("origin_username", [None, "source_channel"])
async def test_forwarded_hidden_channel_list_takes_precedence_over_its_origin(
    monkeypatch: pytest.MonkeyPatch, origin_username: str | None,
) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> SimpleNamespace:
            return SimpleNamespace(pending_action="collection_name")

    text = "🐊 " + "\n".join(f"Канал {index}" for index in range(1, 21))
    targets = [f"https://t.me/channel{index}" for index in range(1, 21)]
    entities = [{
        "type": "text_link",
        "offset": len(text[:text.index(f"Канал {index}")].encode("utf-16-le")) // 2,
        "length": len(f"Канал {index}"), "url": targets[index - 1],
    } for index in range(1, 21)]
    analyze = AsyncMock(return_value=[-10042])
    private = AsyncMock(return_value=False)
    gate = AsyncMock(return_value=True)
    clear = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "owner_from_telegram", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(view_bot, "_gate", gate)
    monkeypatch.setattr(view_bot, "_analyze", analyze)
    monkeypatch.setattr(view_bot, "_analyze_private", private)
    monkeypatch.setattr(view_bot, "_clear_pending_action", clear)
    monkeypatch.setattr(view_bot, "_send_hello_promo", AsyncMock())
    await view_bot.process_view_update({"message": {
        "from": {"id": 42, "is_bot": False, "first_name": "Test"},
        "chat": {"id": 42}, "text": text, "entities": entities,
        "forward_origin": {"type": "channel", "chat": {
            "id": -10099, "username": origin_username,
        }},
    }})
    query = "\n".join(targets)
    gate.assert_awaited_once_with(42, 7, query)
    analyze.assert_awaited_once_with(42, 7, query)
    clear.assert_awaited_once_with(7)
    private.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("send_errors", [False, True])
async def test_private_image_request_reports_failure_unless_part_of_a_batch(
    monkeypatch: pytest.MonkeyPatch, available: bool, send_errors: bool,
) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def scalar(self, _query: object) -> None:
            return None

    send = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=available))
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_reserve_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_send", send)
    assert not await view_bot._analyze_private(42, 7, -10099, send_card=False, send_errors=send_errors)
    if send_errors:
        send.assert_awaited_once()
        assert send.await_args is not None
        assert ("ссылка-приглашение" if available else "временно приостановлен") in send.await_args.args[1]
    else:
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_hello_promo_uses_premium_mascot_and_deep_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    send = AsyncMock()
    monkeypatch.setattr(view_bot, "get_settings", lambda: Settings(interface_bot_username="gramly_hello_bot"))
    monkeypatch.setattr(view_bot, "_send", send)
    await view_bot._send_hello_promo(42)
    assert send.await_args is not None
    assert "Канал измерен" in send.await_args.args[1]
    assert send.await_args.kwargs["icon"] == "mascot"
    assert send.await_args.kwargs["footer"] == (
        "Gramly Hello", "https://t.me/gramly_hello_bot?start=from_view",
    )
    button = send.await_args.kwargs["keyboard"].inline_keyboard[0][0]
    assert button.url == "https://t.me/gramly_hello_bot?start=from_view"
    assert button.text == "Настроить приветствие"


def test_attribution_is_visible_text_not_only_inline_button(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "gramly_welcome.view_bot.get_settings",
        lambda: Settings(view_bot_username="gramly_view_bot"),
    )
    card = attribution("<b>Канал</b>\nНет данных")
    assert card.endswith('<i>GramlyView · <a href="https://t.me/gramly_view_bot">Открыть бот</a></i>')


def test_unknown_metrics_are_not_rendered_as_zero() -> None:
    card = _channel_card(
        "Канал & друзья",
        "public_channel",
        123,
        datetime(2026, 9, 26, tzinfo=UTC),
        ViewWindows(None, None, None, None, None),
    )
    assert "Канал &amp; друзья" in card
    assert "Охват поста к возрасту" in card
    assert all(f"{hours} ч · <b>нет данных</b> · 0 постов" in card for hours in (24, 48, 72))
    assert "<b>ER за 24 ч</b> · нет данных" in card
    assert "Найдено при сборе" not in card
    assert "<blockquote expandable>" not in card


@pytest.mark.asyncio
async def test_cpm_shows_only_a_transparent_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot
    from gramly_welcome.view_reports import ViewReport

    send = AsyncMock()
    clear = AsyncMock()
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "_clear_pending_action", clear)
    monkeypatch.setattr(view_bot, "_report_for", AsyncMock(return_value=ViewReport(
        title="Тестовый канал", subscribers=10_000, observed_at=datetime(2026, 9, 28, tzinfo=UTC),
        points=(), views_24h=12_000, er24=120, views_samples_24h=8, username="testchannel",
    )))
    assert await view_bot._handle_cpm_text(42, 7, "cpm:-1001", "300")
    assert "3 600.00 ₽" in send.call_args.args[1]
    assert "не рыночная цена" in send.call_args.args[1]
    clear.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_network_summary_is_text_with_an_explicit_image_button(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot
    from gramly_welcome.view_reports import ViewReport

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Session:
            return self

        async def execute(self, _statement: object) -> None:
            return None

    now = datetime(2026, 9, 28, tzinfo=UTC)
    reports = [
        ViewReport("A", 1000, now, (), 200, 20, views_48h=300, views_72h=400,
                   views_samples_24h=2, views_samples_48h=3, views_samples_72h=4,
                   scanned_posts_count=8, channel_id=-1001),
        ViewReport("B", 2000, now, (), None, None, scanned_posts_count=6, channel_id=-1002),
    ]
    send = AsyncMock()
    photo = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "_network_reports", AsyncMock(return_value=reports))
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "_send_network_photo", photo)
    await view_bot._send_batch_summary(42, 7, [-1001, -1002, -1003, -1001], failures=["<bad>"], overflow=1)
    send.assert_awaited_once()
    photo.assert_not_awaited()
    text = send.call_args.args[1]
    assert "Сеть · 2 каналов" in text
    assert "Подписчики · <b>3 000</b> · 2/2 каналов" in text
    for hours, views, er in ((24, 200, "20.00"), (48, 300, "30.00"), (72, 400, "40.00")):
        assert f"{hours} ч · <b>{views}</b> · 1/2 каналов" in text
        assert f"{hours} ч · <b>{er}%</b> · 1/2 каналов" in text
    assert "Не удалось проверить 1: &lt;bad&gt;" in text
    assert "Не вошли в расчёт: 1" in text
    assert "Ещё 1 ссылка вне лимита" in text
    assert "Найдено при сборе" not in text
    buttons = [button for row in send.call_args.kwargs["keyboard"].inline_keyboard for button in row]
    assert [button.text for button in buttons] == [
        "Статистика картинкой", "Каналы по отдельности", "Меню",
    ]
    assert buttons[0].callback_data.startswith("view:net:")
    assert buttons[0].callback_data.endswith(":summary")


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_channel_detail_is_text_with_image_button_and_checks_access(
    monkeypatch: pytest.MonkeyPatch, available: bool,
) -> None:
    from gramly_welcome import view_bot
    from gramly_welcome.view_reports import ViewReport

    send, image = AsyncMock(), AsyncMock()
    now = datetime(2026, 10, 2, tzinfo=UTC)
    report = ViewReport("A < B", None, now, (), None, None, channel_id=-1001)
    monkeypatch.setattr(view_bot, "_report_for", AsyncMock(return_value=report if available else None))
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "_send_report_image", image)
    await view_bot._send_channel_detail(42, 7, -1001)
    image.assert_not_awaited()
    send.assert_awaited_once()
    text = send.call_args.args[1]
    if available:
        assert "A &lt; B" in text
        assert "Подписчики · <b>нет данных</b>" in text
        keyboard = send.call_args.kwargs["keyboard"]
        assert keyboard.inline_keyboard[0][0].callback_data == "view:image:-1001"
    else:
        assert "нет доступа" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("data,photo", [
    ("view:image:-1001", False), ("view:net:abc:summary", False), ("view:net:abc:views", True),
    ("view:net:abc:growth", True), ("view:net:abc:mentions", True),
])
async def test_picture_callbacks_send_or_edit_only_picture_without_promo(
    monkeypatch: pytest.MonkeyPatch, data: str, photo: bool,
) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> SimpleNamespace:
            return SimpleNamespace(report_channel_ids=[-1001, -1002], report_key="abc")

    image, network, promo = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "owner_from_telegram", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(view_bot, "view_bot", lambda: SimpleNamespace(answer_callback_query=AsyncMock()))
    monkeypatch.setattr(view_bot, "_clear_pending_action", AsyncMock())
    monkeypatch.setattr(view_bot, "_gate", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_send_report_image", image)
    monkeypatch.setattr(view_bot, "_send_network_photo", network)
    monkeypatch.setattr(view_bot, "_send_hello_promo", promo)
    await view_bot.process_view_update({"callback_query": {
        "id": "cb", "from": {"id": 42, "is_bot": False, "first_name": "Test"}, "data": data,
        "message": {"chat": {"id": 42}, "message_id": 99, **({"photo": [{}]} if photo else {})},
    }})
    if data.startswith("view:image:"):
        image.assert_awaited_once_with(42, 7, -1001)
        network.assert_not_awaited()
    else:
        metric = data.rsplit(":", 1)[1]
        metric = "summary" if metric in {"growth", "mentions"} else metric
        network.assert_awaited_once_with(42, 7, [-1001, -1002], "abc", metric,
                                          message_id=99 if photo else None)
        image.assert_not_awaited()
    promo.assert_not_awaited()


@pytest.mark.asyncio
async def test_network_reports_fetch_each_telegram_id_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot
    from gramly_welcome.view_reports import ViewReport

    report = ViewReport("Канал", 100, datetime(2026, 9, 29, tzinfo=UTC), (), 10, 10,
                        views_samples_24h=1)
    fetch = AsyncMock(return_value=report)
    monkeypatch.setattr(view_bot, "_report_for", fetch)
    assert len(await view_bot._network_reports(7, [-1001, -1001, -1002])) == 2
    assert [call.args[1] for call in fetch.await_args_list] == [-1001, -1002]


@pytest.mark.asyncio
async def test_public_scan_claim_coalesces_duplicate_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from gramly_welcome import view_bot, view_collector

    observed = datetime.now(UTC)
    outcomes = iter([None, "claim", None, None, observed])
    deleted = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Session:
            return self

        async def scalar(self, _statement: object) -> object:
            return next(outcomes)

        async def execute(self, statement: object) -> None:
            deleted.append(statement)

    @asynccontextmanager
    async def lease() -> AsyncIterator[tuple[int, object]]:
        yield 1, object()

    collect = AsyncMock(return_value=True)
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "lease_account", lease)
    monkeypatch.setattr("gramly_welcome.view_bot.secrets.token_hex", lambda _: "claim")
    monkeypatch.setattr(view_collector, "collect_one", collect)
    deadline = asyncio.get_running_loop().time() + 20
    await view_bot._collect_public_if_needed(-1001, "channel", deadline)
    await view_bot._collect_public_if_needed(-1001, "channel", deadline)
    collect.assert_awaited_once()
    assert len(deleted) == 1


def test_global_top_uses_latest_observation_and_measured_metric() -> None:
    now = datetime(2026, 9, 28, tzinfo=UTC)
    rows = [
        ViewPostObservation(channel_id=1, post_id=11, views=500, forwards=20,
                            replies_count=None, reactions_count=10, published_at=now, observed_at=now),
        ViewPostObservation(channel_id=1, post_id=11, views=300, forwards=10,
                            replies_count=None, reactions_count=5, published_at=now, observed_at=now),
        ViewPostObservation(channel_id=2, post_id=22, views=400, forwards=30,
                            replies_count=8, reactions_count=9, published_at=now, observed_at=now),
    ]
    assert [(row.channel_id, row.post_id) for row in _rank_posts(rows, "views")] == [(1, 11), (2, 22)]
    assert [(row.channel_id, row.post_id) for row in _rank_posts(rows, "forwards")] == [(2, 22), (1, 11)]
    assert [(row.channel_id, row.post_id) for row in _rank_posts(rows, "comments")] == [(2, 22)]


def test_report_actions_have_premium_icons_and_navigation() -> None:
    keyboard = _styled_markup(_report_keyboard(-10077, public_username="public_channel"))
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    assert {button.callback_data for button in buttons} >= {
        "view:refresh:-10077", "view:top:-10077",
        "view:export:-10077", "view:menu",
    }
    assert all(button.icon_custom_emoji_id for button in buttons)


def test_view_uses_distinct_icons_for_actions_and_navigation() -> None:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from gramly_welcome.bot_ui import DEFAULT_PREMIUM_EMOJI
    from gramly_welcome.view_bot import VIEW_EMOJI, _menu

    menu = _styled_markup(_menu())
    menu_buttons = [button for row in menu.inline_keyboard for button in row]
    assert all(button.icon_custom_emoji_id for button in menu_buttons)
    assert menu_buttons[0].icon_custom_emoji_id == VIEW_EMOJI["analytics"][0]
    assert menu_buttons[1].icon_custom_emoji_id == VIEW_EMOJI["favorite"][0]
    assert menu_buttons[0].icon_custom_emoji_id != DEFAULT_PREMIUM_EMOJI["analytics"]

    navigation = _styled_markup(InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Назад", callback_data="view:menu"),
        InlineKeyboardButton(text="Далее", callback_data="view:list:key:1"),
    ]]))
    assert [button.icon_custom_emoji_id for button in navigation.inline_keyboard[0]] == [
        VIEW_EMOJI["back"][0], VIEW_EMOJI["next"][0],
    ]


@pytest.mark.asyncio
async def test_view_message_falls_back_if_telegram_rejects_premium(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    send = AsyncMock(side_effect=[
        TelegramBadRequest(method=SendMessage(chat_id=42, text="test"), message="custom emoji not allowed"),
        SimpleNamespace(message_id=1),
    ])
    monkeypatch.setattr(view_bot, "view_bot", lambda: SimpleNamespace(send_message=send))
    monkeypatch.setattr(view_bot, "get_settings", lambda: Settings(view_bot_username="gramly_view_bot"))
    await view_bot._send(42, "<b>Отчёт</b>", keyboard=_report_keyboard(-10077))
    assert "tg-emoji" in send.call_args_list[0].args[1]
    assert "tg-emoji" not in send.call_args_list[1].args[1]
    first = send.call_args_list[0].kwargs["reply_markup"]
    second = send.call_args_list[1].kwargs["reply_markup"]
    assert first.inline_keyboard[0][0].icon_custom_emoji_id
    assert getattr(second.inline_keyboard[0][0], "icon_custom_emoji_id", None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["view:menu", "view:method"])
async def test_back_from_collection_name_treats_next_link_as_channel(
    monkeypatch: pytest.MonkeyPatch, data: str,
) -> None:
    from gramly_welcome import view_bot

    state = SimpleNamespace(pending_action="collection_name", pending_query="")

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Session:
            return self

        async def get(self, _model: object, _key: int) -> object:
            return state

    analyze = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "owner_from_telegram", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(view_bot, "view_bot", lambda: SimpleNamespace(answer_callback_query=AsyncMock()))
    monkeypatch.setattr(view_bot, "_gate", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_send", AsyncMock())
    monkeypatch.setattr(view_bot, "_analyze", analyze)
    user = {"id": 42, "is_bot": False, "first_name": "Test"}
    await view_bot.process_view_update({"callback_query": {
        "id": "cb", "from": user, "data": data, "message": {"chat": {"id": 42}},
    }})
    assert state.pending_action == ""
    await view_bot.process_view_update({"message": {
        "from": user, "chat": {"id": 42}, "text": "https://t.me/public_channel",
    }})
    analyze.assert_awaited_once_with(42, 7, "https://t.me/public_channel")


@pytest.mark.asyncio
async def test_collection_name_rejects_channel_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> object:
            return SimpleNamespace(pending_action="collection_name")

    send = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "_send", send)
    for link in ("https://t.me/public_channel", "https://t.me/+AbCdEfGh12345678"):
        assert await view_bot._handle_collection_text(42, 7, link)
        assert "название коллекции" in send.call_args.args[1]


@pytest.mark.asyncio
async def test_collector_keeps_one_view_bearing_post_beyond_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import view_collector

    now = datetime.now(UTC)
    messages = [
        SimpleNamespace(id=1, date=now - timedelta(hours=1), views=100, forwards=0,
                        replies=None, reactions=None),
        SimpleNamespace(id=2, date=now - timedelta(hours=76), views=None, forwards=None,
                        replies=None, reactions=None),
        SimpleNamespace(id=3, date=now - timedelta(hours=80), views=800, forwards=0,
                        replies=None, reactions=None),
        SimpleNamespace(id=4, date=now - timedelta(hours=90), views=9_000, forwards=0,
                        replies=None, reactions=None),
    ]
    saved_posts: list[ViewPostObservation] = []
    saved_runs: list[ViewCollectionRun] = []

    class Client:
        async def get_entity(self, _username: object) -> SimpleNamespace:
            return SimpleNamespace(username=None)

        async def iter_messages(self, _entity: object, *, limit: int) -> AsyncIterator[SimpleNamespace]:
            assert limit == view_collector.MAX_POSTS_PER_CHANNEL
            for message in messages:
                yield message

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Session:
            return self

        def add_all(self, rows: list[ViewPostObservation]) -> None:
            saved_posts.extend(rows)

        def add(self, row: ViewCollectionRun) -> None:
            saved_runs.append(row)

    monkeypatch.setattr(view_collector, "session_factory", lambda: Session())
    monkeypatch.setattr("gramly_welcome.view_collector.utils.get_peer_id", lambda _entity: -10042)

    assert await view_collector.collect_one(Client(), "channel", -10042)
    assert [row.post_id for row in saved_posts] == [1, 3]
    assert saved_runs[0].complete is True
    assert saved_runs[0].post_count == 1


@pytest.mark.asyncio
async def test_measured_windows_use_only_collected_posts_and_never_invent_history() -> None:
    now = datetime(2026, 9, 26, 1, tzinfo=UTC)
    run = ViewCollectionRun(
        channel_id=-100123,
        observed_at=now - timedelta(minutes=15),
        coverage_start_at=now - timedelta(hours=73),
        complete=True,
        post_count=4,
        error_code="",
    )
    posts = [
        ViewPostObservation(
            channel_id=-100123,
            post_id=1,
            published_at=now - timedelta(hours=30),
            observed_at=now - timedelta(hours=6),
            views=600,
        ),
        ViewPostObservation(
            channel_id=-100123,
            post_id=1,
            published_at=now - timedelta(hours=30),
            observed_at=now - timedelta(hours=5),
            views=800,
        ),
        ViewPostObservation(
            channel_id=-100123,
            post_id=2,
            published_at=now - timedelta(hours=73),
            observed_at=now - timedelta(hours=49),
            views=800,
        ),
        ViewPostObservation(
            channel_id=-100123,
            post_id=2,
            published_at=now - timedelta(hours=73),
            observed_at=now - timedelta(hours=25),
            views=1000,
        ),
        ViewPostObservation(
            channel_id=-100123,
            post_id=2,
            published_at=now - timedelta(hours=73),
            observed_at=now - timedelta(hours=1),
            views=1200,
        ),
        ViewPostObservation(
            channel_id=-100123,
            post_id=3,
            published_at=now - timedelta(hours=80),
            observed_at=now - timedelta(hours=3),
            views=10_000,
        ),
        ViewPostObservation(
            channel_id=-100123, post_id=4, published_at=now - timedelta(hours=10),
            observed_at=run.observed_at, views=100,
        ),
        ViewPostObservation(
            channel_id=-100123, post_id=5, published_at=now - timedelta(hours=30),
            observed_at=run.observed_at, views=300,
        ),
        ViewPostObservation(
            channel_id=-100123, post_id=6, published_at=now - timedelta(hours=60),
            observed_at=run.observed_at, views=500,
        ),
    ]

    class FakeScalars:
        def all(self) -> list[ViewPostObservation]:
            return posts

    class FakeSession:
        async def scalar(self, _statement: object) -> ViewCollectionRun:
            return run

        async def scalars(self, _statement: object) -> FakeScalars:
            return FakeScalars()

    result = await measured_windows(FakeSession(), -100123, 1000, now=now)  # type: ignore[arg-type]
    assert (result.views_24h, result.views_48h, result.views_72h, result.er24_percent) == (
        300,
        500,
        500,
        30.0,
    )
    assert (result.posts_24h, result.posts_48h, result.posts_72h) == (1, 1, 1)
    assert (result.exact_views_24h, result.exact_views_48h, result.exact_views_72h) == (700, 1000, 1200)
    assert (result.exact_posts_24h, result.exact_posts_48h, result.exact_posts_72h) == (2, 1, 1)
    assert result.scanned_posts_count == 4
    run.observed_at = now - timedelta(hours=3)
    assert (await measured_windows(FakeSession(), -100123, 1000, now=now)).views_24h is None  # type: ignore[arg-type]
    run.observed_at = now - timedelta(minutes=15)
    unsampled = posts[:]
    posts[:] = [posts[5]]
    no_history = await measured_windows(FakeSession(), -100123, 1000, now=now)  # type: ignore[arg-type]
    assert (no_history.views_24h, no_history.views_48h, no_history.views_72h) == (None, None, None)
    assert (no_history.posts_24h, no_history.posts_48h, no_history.posts_72h) == (0, 0, 0)
    posts[:] = unsampled
    run.complete = False
    run.coverage_start_at = now - timedelta(hours=12)
    missing = await measured_windows(FakeSession(), -100123, 1000, now=now)  # type: ignore[arg-type]
    assert missing.views_24h is None and missing.er24_percent is None
    run.coverage_start_at = now - timedelta(hours=49)
    partial = await measured_windows(FakeSession(), -100123, 1000, now=now)  # type: ignore[arg-type]
    assert (partial.views_24h, partial.views_48h, partial.views_72h) == (300, 500, None)


@pytest.mark.asyncio
async def test_recent_posts_are_reported_without_exact_age_samples() -> None:
    now = datetime(2026, 9, 28, 6, 13, tzinfo=UTC)
    run = ViewCollectionRun(
        channel_id=-1003758090845, observed_at=now,
        coverage_start_at=now - timedelta(hours=75), complete=True,
        post_count=61, error_code="",
    )
    posts = [
        ViewPostObservation(
            channel_id=run.channel_id, post_id=post_id,
            published_at=now - timedelta(hours=12), observed_at=now, views=100 + post_id,
        )
        for post_id in range(1, 62)
    ]

    class FakeScalars:
        def all(self) -> list[ViewPostObservation]:
            return posts

    class FakeSession:
        async def scalar(self, _statement: object) -> ViewCollectionRun:
            return run

        async def scalars(self, _statement: object) -> FakeScalars:
            return FakeScalars()

    result = await measured_windows(FakeSession(), run.channel_id, 1000, now=now)  # type: ignore[arg-type]
    assert result.scanned_posts_count == 61
    assert (result.posts_24h, result.posts_48h, result.posts_72h) == (1, 1, 1)
    assert (result.views_24h, result.views_48h, result.views_72h) == (161, 161, 161)
    assert (result.exact_posts_24h, result.exact_posts_48h, result.exact_posts_72h) == (0, 0, 0)


@pytest.mark.asyncio
async def test_closest_post_uses_exact_age_and_ignores_higher_distant_views() -> None:
    now = datetime(2026, 9, 30, tzinfo=UTC)
    run = ViewCollectionRun(channel_id=-10042, observed_at=now,
                            coverage_start_at=now - timedelta(hours=75),
                            complete=True, post_count=8, error_code="")
    posts = [ViewPostObservation(channel_id=-10042, post_id=i, observed_at=now,
                                 published_at=now - timedelta(hours=age), views=views)
             for i, (age, views) in enumerate((
                 (2, 50), (24, 100), (25, 600), (48, 200),
                 (49, 700), (72, 300), (73, 800), (74, 9_999),
             ), 1)]

    class Session:
        async def scalar(self, _statement: object) -> ViewCollectionRun:
            return run

        async def scalars(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: posts)

    windows = await measured_windows(Session(), -10042, 1000, now=now, include_exact=False)  # type: ignore[arg-type]
    assert (windows.views_24h, windows.views_48h, windows.views_72h) == (100, 200, 300)
    assert (windows.posts_24h, windows.posts_48h, windows.posts_72h) == (1, 1, 1)


@pytest.mark.asyncio
async def test_closest_post_prefers_older_on_equal_distance() -> None:
    now = datetime(2026, 9, 30, tzinfo=UTC)
    run = ViewCollectionRun(channel_id=-10042, observed_at=now,
                            coverage_start_at=now - timedelta(hours=75),
                            complete=True, post_count=7, error_code="")
    posts = [ViewPostObservation(channel_id=-10042, post_id=i, observed_at=now,
                                 published_at=now - timedelta(hours=age), views=views)
             for i, (age, views) in enumerate((
                 (23, 9_000), (25, 600), (47, 8_000), (49, 700),
                 (71, 7_000), (73, 800), (74, 99_999),
             ), 1)]

    class Session:
        async def scalar(self, _statement: object) -> ViewCollectionRun:
            return run

        async def scalars(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: posts)

    windows = await measured_windows(Session(), -10042, 1000, now=now, include_exact=False)  # type: ignore[arg-type]
    assert (windows.views_24h, windows.views_48h, windows.views_72h) == (600, 700, 800)
    assert (windows.posts_24h, windows.posts_48h, windows.posts_72h) == (1, 1, 1)


@pytest.mark.asyncio
async def test_view_gate_denies_unconfigured_and_telegram_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _model: object, _key: int) -> object:
            return SimpleNamespace(id=7, telegram_id=42)

    send = AsyncMock()
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "view_bot", lambda: object())
    monkeypatch.setattr(
        view_bot,
        "required_channel_config",
        AsyncMock(
            return_value=SimpleNamespace(
                enabled=False,
                channel_id=0,
                url="",
                title="News",
            )
        ),
    )
    assert not await view_bot._gate(42, 7)
    assert "не настроена" in send.call_args.args[1]

    monkeypatch.setattr(
        view_bot,
        "required_channel_config",
        AsyncMock(
            return_value=SimpleNamespace(
                enabled=True,
                channel_id=-1001,
                url="https://t.me/news",
                title="News",
            )
        ),
    )
    monkeypatch.setattr(
        view_bot,
        "check_required_membership",
        AsyncMock(
            return_value=SimpleNamespace(
                allowed=True,
                temporarily_unavailable=True,
            )
        ),
    )
    assert not await view_bot._gate(42, 7)
    assert "Не удалось проверить" in send.call_args.args[1]


@pytest.mark.asyncio
async def test_private_report_requires_a_link_for_the_requesting_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def scalar(self, statement: object) -> object:
            if "view_channel_snapshot" in str(statement):
                return ViewChannelSnapshot(
                    channel_id=-10077, username="", title="Только по приглашению",
                    subscriber_count=100, observed_at=datetime.now(UTC),
                )
            return None

    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    assert await view_bot._report_for(42, -10077) is None


@pytest.mark.asyncio
async def test_public_report_rechecks_channel_identity_before_export(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    session_closed = False

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            nonlocal session_closed
            session_closed = True
            return None

        async def scalar(self, _statement: object) -> ViewChannelSnapshot:
            return ViewChannelSnapshot(
                channel_id=-10077, username="old_public", title="Бывший публичный",
                subscriber_count=100, observed_at=datetime.now(UTC),
            )

        async def scalars(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: [])

    async def changed_identity(_username: str) -> SimpleNamespace:
        assert session_closed
        return SimpleNamespace(id=-10088, type=ChatType.CHANNEL)

    bot = SimpleNamespace(get_chat=AsyncMock(side_effect=changed_identity))
    monkeypatch.setattr(view_bot, "session_factory", lambda: Session())
    monkeypatch.setattr(view_bot, "view_bot", lambda: bot)
    monkeypatch.setattr(view_bot, "measured_windows", AsyncMock(return_value=ViewWindows(None, None, None, None, None)))
    assert await view_bot._report_for(42, -10077) is None
    bot.get_chat.assert_awaited_once_with("@old_public")


@pytest.mark.asyncio
async def test_public_analysis_does_not_start_below_three_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    send = AsyncMock()
    reserve = AsyncMock()
    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=False))
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "_reserve_analysis", reserve)
    await view_bot._analyze(123, 42, "https://t.me/durov")
    assert "менее трёх" in send.call_args.args[1]
    reserve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_heavy_admission_reports_pressure_without_consuming_reservation(
    monkeypatch: pytest.MonkeyPatch, available: bool,
) -> None:
    from gramly_welcome import view_bot
    reserve = AsyncMock(return_value=True)
    send = AsyncMock()
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=available))
    monkeypatch.setattr(view_bot, "_reserve_analysis", reserve)
    monkeypatch.setattr(view_bot, "_send", send)
    assert await view_bot._admit_analysis(42, 7) is available
    if available:
        reserve.assert_awaited_once_with(7)
        send.assert_not_awaited()
    else:
        reserve.assert_not_awaited()
        assert send.await_args is not None
        assert "Анализ временно приостановлен" in send.await_args.args[1]
