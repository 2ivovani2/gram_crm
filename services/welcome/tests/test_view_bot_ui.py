import pytest

from gramly_welcome import view_bot
from gramly_welcome.config import Settings


def test_view_menu_puts_analysis_first_and_keeps_navigation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(view_bot, "get_settings", lambda: Settings(interface_bot_username="gramly_hello_bot"))
    rows = view_bot._menu().inline_keyboard
    assert rows[0][0].callback_data == "view:analyze"
    assert {button.callback_data for row in rows for button in row if button.callback_data} >= {
        "view:favorites", "view:collections",
    }
    assert all(button.callback_data != "view:method" for row in rows for button in row)


def test_view_report_actions_include_monitoring_without_crowding_rows() -> None:
    rows = view_bot._report_keyboard(-10077, public_username="public_channel").inline_keyboard
    assert rows[0][0].text == "Статистика картинкой"
    assert rows[0][0].callback_data == "view:image:-10077"
    assert all(len(row) <= 2 for row in rows)
    assert any(button.callback_data == "view:monitor:toggle:-10077" for row in rows for button in row)
    assert rows[-1][-1].callback_data == "view:menu"
    assert all(button.callback_data != "view:method" for row in rows for button in row)


def test_network_picture_has_four_short_metrics_in_two_rows() -> None:
    rows = view_bot._network_keyboard("abc", "views").inline_keyboard
    assert [[button.text for button in row] for row in rows[:2]] == [
        ["Сводка", "Подписчики"], ["• Просмотры", "ER"],
    ]
    assert [button.callback_data for row in rows[:2] for button in row] == [
        "view:net:abc:summary", "view:net:abc:subscribers", "view:net:abc:views", "view:net:abc:er",
    ]
