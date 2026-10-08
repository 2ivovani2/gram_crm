from __future__ import annotations

from gramly_welcome.content_compiler import AttachmentSpec, compile_step


def media(kind: str, index: int) -> AttachmentSpec:
    return AttachmentSpec(kind, f"objects/{index}", f"file-{index}.{kind}")


def test_compiles_mixed_media_into_telegram_legal_groups() -> None:
    operations = compile_step(
        {"type": "media_group", "items": []},
        [
            media("photo", 1),
            media("video", 2),
            media("document", 3),
            media("document", 4),
            media("audio", 5),
            media("audio", 6),
            media("sticker", 7),
        ],
    )

    assert [item.operation_type for item in operations] == [
        "media_group",
        "media_group",
        "media_group",
        "sticker",
    ]
    assert [[entry["media_type"] for entry in item.media] for item in operations] == [
        ["photo", "video"],
        ["document", "document"],
        ["audio", "audio"],
        ["sticker"],
    ]


def test_splits_media_groups_at_ten_items() -> None:
    operations = compile_step(
        {"type": "media_group", "items": []},
        [media("photo", index) for index in range(21)],
    )

    assert [len(item.media) for item in operations] == [10, 10, 1]
    assert operations[-1].operation_type == "photo"


def test_keyboard_keeps_all_album_items() -> None:
    keyboard = {
        "kind": "inline",
        "rows": [[{"text": "Open", "action_type": "url", "value": "https://gramly.tech"}]],
    }
    operations = compile_step(
        {"type": "media_group", "items": []},
        [media("photo", 1), media("video", 2), media("photo", 3)],
        keyboard,
    )

    assert [item.operation_type for item in operations] == ["media_group", "text"]
    assert len(operations[0].media) == 3
    assert operations[1].payload["keyboard"] == keyboard


def test_two_item_album_with_keyboard_stays_album() -> None:
    keyboard = {"kind": "reply", "rows": [[{"text": "Continue"}]]}
    operations = compile_step(
        {"type": "media_group", "items": []},
        [media("photo", 1), media("video", 2)],
        keyboard,
    )

    assert [item.operation_type for item in operations] == ["media_group", "text"]
    assert "keyboard" not in operations[0].payload
    assert operations[1].payload["keyboard"] == keyboard


def test_preserves_premium_emoji_entities_without_rewriting_offsets() -> None:
    entity = {
        "type": "custom_emoji",
        "offset": 7,
        "length": 2,
        "custom_emoji_id": "5368324170671202286",
    }
    operations = compile_step({"type": "text", "text": "Привет ✨", "entities": [entity]}, [])

    assert operations[0].payload["entities"] == [entity]


def test_composite_text_uses_step_link_preview_preference() -> None:
    operations = compile_step(
        {
            "type": "composite",
            "link_preview_enabled": False,
            "sequence": [
                {"kind": "message", "payload": {"type": "text", "text": "https://gramly.tech"}},
                {"kind": "attachment", "attachment_index": 0},
            ],
        },
        [media("photo", 1)],
    )
    assert operations[0].operation_type == "text"
    assert operations[0].payload["link_preview_enabled"] is False
    assert operations[1].operation_type == "photo"


def test_text_becomes_first_attachment_caption() -> None:
    operations = compile_step(
        {"type": "text", "text": "Привет", "entities": []},
        [media("photo", 1)],
    )

    assert operations[0].operation_type == "photo"
    assert operations[0].payload["caption"] == "Привет"


def test_composite_step_preserves_editor_order_and_groups_only_adjacent_media() -> None:
    quote = {
        "type": "expandable_blockquote",
        "offset": 0,
        "length": 12,
    }
    operations = compile_step(
        {
            "type": "composite",
            "sequence": [
                {
                    "kind": "message",
                    "payload": {
                        "type": "text",
                        "text": "Важный текст",
                        "entities": [quote],
                    },
                },
                {"kind": "attachment", "attachment_index": 0},
                {"kind": "attachment", "attachment_index": 1},
                {
                    "kind": "message",
                    "payload": {"type": "text", "text": "После альбома"},
                },
                {"kind": "attachment", "attachment_index": 2},
            ],
        },
        [media("photo", 1), media("video", 2), media("document", 3)],
    )

    assert [item.operation_type for item in operations] == [
        "text",
        "media_group",
        "text",
        "document",
    ]
    assert operations[0].payload["entities"] == [quote]
    assert [item["media_type"] for item in operations[1].media] == ["photo", "video"]


def test_composite_attachment_keeps_caption_entities() -> None:
    entity = {"type": "blockquote", "offset": 0, "length": 6}
    attachment = AttachmentSpec(
        "photo",
        "objects/photo",
        payload={"caption": "Цитата", "caption_entities": [entity]},
    )

    operations = compile_step(
        {
            "type": "composite",
            "sequence": [{"kind": "attachment", "attachment_index": 0}],
        },
        [attachment],
    )

    assert operations[0].payload["caption_entities"] == [entity]


def test_album_text_and_individual_captions_are_not_duplicated() -> None:
    keyboard = {"kind": "inline", "rows": [[{"text": "Open", "action_type": "url", "value": "https://gramly.tech"}]]}
    for count in (2, 3, 5):
        attachments = [media("photo", i) for i in range(count)]
        attachments[1] = AttachmentSpec("photo", "objects/individual", payload={"caption": "Own caption"})
        payload = {"type": "text", "text": "Main ⭐", "entities": [
            {"type": "custom_emoji", "offset": 5, "length": 2, "custom_emoji_id": "123"}]}
        operations = compile_step(payload, attachments, keyboard)
        assert [op.operation_type for op in operations] == ["media_group", "text"]
        assert len(operations[0].media) == count
        assert "caption" not in operations[0].media[0]["payload"]
        assert operations[0].media[1]["payload"]["caption"] == "Own caption"
        assert operations[1].payload["text"] == payload["text"]
        assert operations[1].payload["entities"] == payload["entities"]
        # Existing edited messages can mirror the main text in the first file.
        attachments[0] = AttachmentSpec("photo", "objects/first", payload={
            "caption": payload["text"], "caption_entities": payload["entities"]})
        mirrored = compile_step(payload, attachments, keyboard)
        assert "caption" not in mirrored[0].media[0]["payload"]
        assert mirrored[0].media[1]["payload"]["caption"] == "Own caption"
