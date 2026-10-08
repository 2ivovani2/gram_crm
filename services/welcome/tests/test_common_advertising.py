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
    operations, links = compile_ad(creative, token, "https://gramly.tech/welcome")
    operation = operations[0]
    assert len(operations) == 1
    assert operation.operation_type == "photo" and len(operation.media) == 1
    assert operation.media[0]["payload"]["caption_entities"][0]["custom_emoji_id"] == "123456"
    assert operation.payload["keyboard"]["rows"][0][1]["value"].endswith(f"/{token}/1")
    assert [link["url"] for link in links] == ["https://gramly.tech/one", "https://gramly.tech/two"]
    assert creative.spec["keyboard"]["rows"][0][0]["value"] == "https://gramly.tech/one"


@pytest.mark.parametrize("invalid", [
    {"delay_after_seconds": -1},
    {"delay_after_seconds": 15552001},
    {"payload": {"type": "text", "text": "x", "sequence": []}},
    {"payload": {"type": "text", "text": "x", "entities": [{"type": "bold", "offset": 9, "length": 1}]}},
    {"payload": {"type": "text", "text": "x" * 4097}},
    {"payload": {"type": "text", "text": "x" * 1025}, "attachments": [
        {"media_type": "photo", "storage_key": "catalog/uploads/" + "a" * 64 + ".png"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "catalog/../../owner/file"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "welcome-bots/private/file"}]},
    {"attachments": [{"media_type": "sticker", "storage_key": "catalog/uploads/" + "a" * 64 + ".webp"}]},
    {"attachments": [{"media_type": "photo", "storage_key": "catalog/uploads/" + "a" * 64 + ".png"}] * 4},
    {"keyboard": {"kind": "inline", "rows": [[{"text": "x", "action_type": "subscribe", "value": ""}]]}},
    {"keyboard": {"kind": "inline", "rows": [[{"text": "x", "action_type": "url", "value": "javascript:alert(1)"}]]}},
])
def test_server_rejects_invalid_single_message(invalid: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AdvertisingStep.model_validate(spec(**invalid))


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("buttons", [False, True])
def test_multiple_media_preserves_text_emoji_order_and_tracking(count: int, buttons: bool) -> None:
    attachments = [{"media_type": kind, "storage_key": "catalog/uploads/" + str(i) * 64 + ".png",
                    "payload": {}} for i, kind in enumerate(("photo", "video", "photo")[:count])]
    creative = AdCreative(name="Album", revision=1,
                          spec=spec(attachments=attachments, **({} if buttons else {"keyboard": None})))
    operations, links = compile_ad(creative, uuid.uuid4(), "https://gramly.tech/welcome")
    media = [item for operation in operations for item in operation.media]
    assert [item["storage_key"] for item in media] == [item["storage_key"] for item in attachments]
    if buttons:
        assert operations[-1].payload["text"] == "Привет ⭐"
        assert operations[-1].payload["entities"][0]["custom_emoji_id"] == "123456"
        assert "caption" not in media[0]["payload"]
    else:
        assert media[0]["payload"]["caption"] == "Привет ⭐"
        assert media[0]["payload"]["caption_entities"][0]["custom_emoji_id"] == "123456"
    assert len(links) == (2 if buttons else 0)
    assert ("keyboard" in operations[-1].payload) == buttons
    assert all("keyboard" not in operation.payload for operation in operations[:-1])
    if not buttons:
        assert len(operations) == 1 and operations[0].operation_type == "media_group"


async def test_every_advertising_attachment_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import HTTPException

    from gramly_welcome import admin_api, storage
    from gramly_welcome.config import Settings

    attachments = [{"media_type": "photo", "original_name": "photo.png",
                    "storage_key": "catalog/uploads/" + str(i) * 64 + ".png"} for i in range(3)]
    bodies = [io.BytesIO(b"\x89PNG\r\n\x1a\n"), io.BytesIO(b"invalid")]
    client = SimpleNamespace(get_object=Mock(side_effect=[{"Body": body, "ContentLength": 70} for body in bodies]))
    monkeypatch.setattr(storage, "ObjectStorage", lambda settings: SimpleNamespace(client=client, bucket="isolated"))
    with pytest.raises(HTTPException) as error:
        await admin_api._advertising_media(AdvertisingStep.model_validate(spec(attachments=attachments)), Settings())
    assert error.value.status_code == 422
    assert [call.kwargs["Key"] for call in client.get_object.call_args_list] == [item["storage_key"] for item in attachments[:2]]
    assert all(body.closed for body in bodies)
