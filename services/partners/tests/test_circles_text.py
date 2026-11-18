from types import SimpleNamespace

import pytest

from gramly_partners.circles_text import Span, render_text, validate_text
from gramly_partners.circles_ui import EMOJI


def test_safe_telegram_text_round_trip():
    identifier, fallback = EMOJI["shop"]
    text = f"😀 {fallback}\n<b>Кружок</b>"
    length = len(fallback.encode("utf-16-le")) // 2
    spans = {"teaser": [
        Span(type="custom_emoji", offset=3, length=length, custom_emoji_id=identifier),
        Span(type="bold", offset=4 + length, length=13),
    ]}
    row = SimpleNamespace(teaser=text, rich_text=validate_text(spans, {"teaser": text}))
    assert render_text(row, "teaser") == (
        f'😀 <tg-emoji emoji-id="{identifier}">{fallback}</tg-emoji>\n<b>&lt;b&gt;Кружок&lt;/b&gt;</b>'
    )
    assert render_text(row, "teaser", transform=lambda _: "<public>") == "&lt;public&gt;"


def test_rejects_invalid_utf16_offsets_and_unknown_emoji():
    with pytest.raises(ValueError):
        validate_text({"name": [Span(type="bold", offset=1, length=1)]}, {"name": "😀"})
    with pytest.raises(ValueError):
        validate_text({"name": [Span(type="custom_emoji", offset=0, length=2, custom_emoji_id="999")]},
                      {"name": "😀"})


def test_legacy_and_truncated_formatting():
    assert render_text(SimpleNamespace(profile="<old>\n"), "profile") == "&lt;old&gt;\n"
    identifier, fallback = EMOJI["watch"]
    text = f"абв{fallback}xyz"
    spans = validate_text({"profile": [Span(type="custom_emoji", offset=3,
                                           length=len(fallback.encode("utf-16-le")) // 2,
                                           custom_emoji_id=identifier)]}, {"profile": text})
    row = SimpleNamespace(profile=text, rich_text=spans)
    assert render_text(row, "profile", limit=3) == "абв…"
    assert render_text(row, "profile", limit=4).endswith("…")


def test_verified_pack_emoji_round_trip_and_fallback_validation():
    spans = {"profile": [Span(type="custom_emoji", offset=0, length=2, custom_emoji_id="123456789")]}
    result = validate_text(spans, {"profile": "😀"}, {"123456789": "😀"})
    assert render_text(SimpleNamespace(profile="😀", rich_text=result), "profile") == (
        '<tg-emoji emoji-id="123456789">😀</tg-emoji>'
    )
    with pytest.raises(ValueError):
        validate_text(spans, {"profile": "😀"}, {"123456789": "⭐"})


@pytest.mark.asyncio
async def test_pack_ids_are_verified_through_telegram(monkeypatch):
    from gramly_partners.circles_admin import verified_emojis
    from gramly_partners.telegram import Telegram

    body = SimpleNamespace(rich_text={"profile": [
        Span(type="custom_emoji", offset=0, length=2, custom_emoji_id="123456789"),
    ]})
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(interface_bot_token="fixture"))))

    async def call(self, token, method, payload):
        assert token == "fixture" and method == "getCustomEmojiStickers"
        assert payload == {"custom_emoji_ids": ["123456789"]}
        return [{"custom_emoji_id": "123456789", "emoji": "😀"}]

    monkeypatch.setattr(Telegram, "call", call)
    assert await verified_emojis(body, request) == {"123456789": "😀"}
