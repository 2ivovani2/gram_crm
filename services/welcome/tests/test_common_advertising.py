from __future__ import annotations

import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from gramly_welcome.advertising import AdvertisingStep, compile_ad
from gramly_welcome.models import AdCreative


def spec(**overrides: Any) -> dict[str, Any]:
    return {"payload": {"type": "text", "text": "Привет ⭐", "entities": [
        {"type": "custom_emoji", "offset": 7, "length": 1, "custom_emoji_id": "123456"}]},
        "attachments": [], "keyboard": {"kind": "inline", "rows": [[
            {"text": "Первая", "action_type": "url", "value": "https://gramly.tech/one", "style": "default"},
            {"text": "Вторая", "action_type": "url", "value": "https://gramly.tech/two", "style": "primary"}]]},
        "delay_after_seconds": 0, **overrides}


def test_compilation_preserves_emoji_media_and_all_links() -> None:
    attachment = {"media_type": "photo", "storage_key": "catalog/uploads/" + "a" * 64 + ".png",
        "mime_type": "image/png", "size": 70, "payload": {}}
    creative = AdCreative(name="Promo", revision=1, spec=spec(attachments=[attachment]))
    token = uuid.uuid4()
    operation, links = compile_ad(creative, token, "https://gramly.tech/welcome")
    assert operation.operation_type == "photo" and len(operation.media) == 1
    assert operation.media[0]["payload"]["caption_entities"][0]["custom_emoji_id"] == "123456"
    assert operation.payload["keyboard"]["rows"][0][1]["value"].endswith(f"/{token}/1")
    assert [link["url"] for link in links] == ["https://gramly.tech/one", "https://gramly.tech/two"]
    assert creative.spec["keyboard"]["rows"][0][0]["value"] == "https://gramly.tech/one"


@pytest.mark.parametrize("invalid", [
    {"delay_after_seconds": 1},
    {"payload": {"type": "text", "text": "x", "sequence": []}},
    {"payload": {"type": "text", "text": "x", "entities": [{"type": "bold", "offset": 9, "length": 1}]}},
    {"payload": {"type": "text", "text": "x" * 4097}},
    {"payload": {"type": "text", "text": "x" * 1025}, "attachments": [
        {"media_type": "photo", "storage_key": "catalog/uploads/" + "a" * 64 + ".png"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "catalog/../../owner/file"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "welcome-bots/private/file"}]},
    {"attachments": [{"media_type": "sticker", "storage_key": "catalog/uploads/" + "a" * 64 + ".webp"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "catalog/uploads/" + "a" * 64 + ".png"}] * 2},
    {"keyboard": {"kind": "inline", "rows": [[{"text": "x", "action_type": "subscribe", "value": ""}]]}},
    {"keyboard": {"kind": "inline", "rows": [[{"text": "x", "action_type": "url", "value": "javascript:alert(1)"}]]}},
])
def test_server_rejects_invalid_single_message(invalid: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AdvertisingStep.model_validate(spec(**invalid))
