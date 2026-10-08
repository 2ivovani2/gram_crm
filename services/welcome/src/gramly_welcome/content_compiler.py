from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AttachmentSpec:
    media_type: str
    storage_key: str
    original_name: str = ""
    mime_type: str = ""
    size: int = 0
    payload: dict[str, Any] | None = None

    def as_media(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "media_type": self.media_type,
            "storage_key": self.storage_key,
            "original_name": self.original_name,
            "mime_type": self.mime_type,
            "size": self.size,
            "payload": payload,
        }


@dataclass(frozen=True)
class CompiledOperation:
    operation_type: str
    payload: dict[str, Any]
    media: list[dict[str, Any]]


def _group_family(media_type: str) -> str | None:
    if media_type in {"photo", "video"}:
        return "visual"
    if media_type == "audio":
        return "audio"
    if media_type == "document":
        return "document"
    return None


def _payloads_for_attachments(
    step_payload: dict[str, Any], attachments: list[AttachmentSpec]
) -> list[dict[str, Any]]:
    raw_items = step_payload.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    result: list[dict[str, Any]] = []
    for index, attachment in enumerate(attachments):
        payload = dict(attachment.payload or {})
        if index < len(items) and isinstance(items[index], dict):
            payload = {**items[index], **payload}
        elif index == 0:
            for key in ("caption", "caption_entities", "has_spoiler"):
                if key in step_payload and key not in payload:
                    payload[key] = step_payload[key]
            if step_payload.get("type") == "text" and step_payload.get("text"):
                payload.setdefault("caption", step_payload["text"])
                payload.setdefault("caption_entities", step_payload.get("entities"))
        result.append(payload)
    return result


def _single_operation(media: dict[str, Any]) -> CompiledOperation:
    return CompiledOperation(
        operation_type=str(media["media_type"]),
        payload=dict(media.get("payload") or {}),
        media=[media],
    )


def _split_media(media: list[dict[str, Any]]) -> list[CompiledOperation]:
    operations: list[CompiledOperation] = []
    cursor = 0
    while cursor < len(media):
        family = _group_family(str(media[cursor]["media_type"]))
        end = cursor + 1
        while (
            family is not None and end < len(media) and _group_family(str(media[end]["media_type"])) == family
        ):
            end += 1
        run = media[cursor:end]
        if family is None or len(run) == 1:
            operations.extend(_single_operation(item) for item in run)
        else:
            for offset in range(0, len(run), 10):
                chunk = run[offset : offset + 10]
                if len(chunk) == 1:
                    operations.append(_single_operation(chunk[0]))
                else:
                    operations.append(CompiledOperation("media_group", {"family": family}, chunk))
        cursor = end
    return operations


def _attach_keyboard(
    operations: list[CompiledOperation], keyboard: dict[str, Any],
    text_payload: dict[str, Any] | None = None,
) -> list[CompiledOperation]:
    if not operations:
        return operations
    last = operations[-1]
    if last.operation_type == "media_group":
        # sendMediaGroup has no reply_markup. Keep the entire album and put
        # its buttons in a separately retryable text operation.
        operations.append(CompiledOperation("text", text_payload or {
            "type": "text", "text": "Ссылки к сообщению",
        }, []))
        last = operations[-1]
    operations[-1] = CompiledOperation(
        last.operation_type,
        {**last.payload, "keyboard": keyboard},
        last.media,
    )
    return operations


def compile_step(
    step_payload: dict[str, Any],
    attachments: list[AttachmentSpec],
    keyboard: dict[str, Any] | None = None,
) -> list[CompiledOperation]:
    """Compile one logical editor step into legal, independently retryable Bot API calls."""
    sequence = step_payload.get("sequence")
    if isinstance(sequence, list):
        operations: list[CompiledOperation] = []
        pending_media: list[dict[str, Any]] = []

        def flush_media() -> None:
            nonlocal pending_media
            if pending_media:
                operations.extend(_split_media(pending_media))
                pending_media = []

        for raw_item in sequence:
            if not isinstance(raw_item, dict):
                continue
            if raw_item.get("kind") == "attachment":
                try:
                    attachment_index = int(raw_item["attachment_index"])
                    attachment = attachments[attachment_index]
                except (KeyError, TypeError, ValueError, IndexError):
                    continue
                pending_media.append(
                    attachment.as_media(dict(attachment.payload or {}))
                )
                continue
            if raw_item.get("kind") == "message" and isinstance(raw_item.get("payload"), dict):
                flush_media()
                payload = dict(raw_item["payload"])
                if payload.get("type", "text") == "text" and "link_preview_enabled" in step_payload:
                    payload["link_preview_enabled"] = step_payload["link_preview_enabled"]
                operations.append(
                    CompiledOperation(str(payload.get("type") or "text"), payload, [])
                )
        flush_media()
        if not operations:
            operations = [CompiledOperation("text", {"type": "text", "text": ""}, [])]
    elif not attachments:
        operation_type = str(step_payload.get("type") or "text")
        operations = [CompiledOperation(operation_type, dict(step_payload), [])]
    else:
        item_payloads = _payloads_for_attachments(step_payload, attachments)
        media = [attachment.as_media(item_payloads[index]) for index, attachment in enumerate(attachments)]
        operations = _split_media(media)
    text_payload = None
    if keyboard and operations and operations[-1].operation_type == "media_group" and not isinstance(sequence, list):
        text = step_payload.get("text") or step_payload.get("caption")
        if text:
            text_payload = {"type": "text", "text": text,
                "entities": step_payload.get("entities") or step_payload.get("caption_entities") or [],
                "link_preview_enabled": step_payload.get("link_preview_enabled", False)}
            # Remove only the caption synthesized from the step, preserving
            # independently authored attachment captions and their entities.
            first_payload = attachments[0].payload or {}
            raw_items = step_payload.get("items")
            items = raw_items if isinstance(raw_items, list) else []
            item_payload = items[0] if items and isinstance(items[0], dict) else {}
            primary_caption = {**item_payload, **first_payload}
            mirrors_text = primary_caption.get("caption") == text and (
                primary_caption.get("caption_entities") or []) == text_payload["entities"]
            if ("caption" not in first_payload and "caption" not in item_payload) or mirrors_text:
                first = operations[0]
                media = [dict(item) for item in first.media]
                media[0]["payload"] = {k: v for k, v in media[0]["payload"].items()
                    if k not in {"caption", "caption_entities"}}
                payload = dict(first.payload) if first.operation_type == "media_group" else media[0]["payload"]
                operations[0] = CompiledOperation(first.operation_type, payload, media)
    return _attach_keyboard(operations, keyboard, text_payload) if keyboard else operations
