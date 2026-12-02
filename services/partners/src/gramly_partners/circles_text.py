"""Plain text and a small allowlist of Telegram formatting spans."""
import logging
from html import escape
from typing import Literal
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field

from .circles_ui import EMOJI


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["bold", "italic", "custom_emoji"]
    offset: int = Field(ge=0, le=4000)
    length: int = Field(gt=0, le=4000)
    custom_emoji_id: str | None = Field(default=None, pattern=r"^\d{1,20}$")


def utf16_boundaries(value):
    positions = {0: 0}
    offset = 0
    for index, char in enumerate(value, 1):
        offset += 1 if ord(char) <= 0xFFFF else 2
        positions[offset] = index
    return positions


def validate_text(spans_by_field, fields, verified_emoji=None):
    if spans_by_field.keys() - fields.keys():
        raise ValueError("Разметка указана для неизвестного поля")
    fallbacks = {**dict(EMOJI.values()), **(verified_emoji or {})}
    result = {}
    for field, spans in spans_by_field.items():
        if len(spans) > 64:
            raise ValueError("В одном поле допустимо до 64 элементов оформления")
        value = fields[field]
        boundaries = utf16_boundaries(value)
        previous = 0
        for span in sorted(spans, key=lambda item: item.offset):
            end = span.offset + span.length
            start_index, end_index = boundaries.get(span.offset), boundaries.get(end)
            if span.offset < previous or start_index is None or end_index is None:
                raise ValueError("Проверьте выделение текста и повторите оформление")
            if span.type == "custom_emoji":
                if fallbacks.get(span.custom_emoji_id) != value[start_index:end_index]:
                    # Categories locate stale offsets without logging message text or codepoints.
                    logging.getLogger(__name__).warning(
                        "circles_emoji_span_rejected emoji_id=%s known=%s offset=%s length=%s categories=%s",
                        span.custom_emoji_id, span.custom_emoji_id in fallbacks, span.offset, span.length,
                        ",".join(category(char) for char in value[start_index:end_index][:8]),
                    )
                    raise ValueError("Выберите эмодзи из каталога")
            elif span.custom_emoji_id is not None:
                raise ValueError("ID эмодзи применим только к эмодзи")
            previous = end
        if spans:
            result[field] = [span.model_dump(exclude_none=True)
                             for span in sorted(spans, key=lambda item: item.offset)]
    return result


def render_text(row, field, *, transform=None, limit=None):
    source = str(getattr(row, field))
    value = transform(source) if transform else source
    spans = (getattr(row, "rich_text", None) or {}).get(field, []) if value == source else []
    return render_value(value, spans, limit=limit)


def render_value(value, spans, *, limit=None):
    suffix = ""
    if limit is not None and len(value) > limit:
        cutoff = sum(1 if ord(char) <= 0xFFFF else 2 for char in value[:limit])
        if span := next((item for item in spans if item["offset"] < cutoff <
                         item["offset"] + item["length"] and item["type"] == "custom_emoji"), None):
            limit = utf16_boundaries(value)[span["offset"]]
        value = value[:limit].rstrip()
        suffix = "…"
    if not spans:
        return escape(value) + suffix
    positions = utf16_boundaries(value)
    out = []
    previous = 0
    for span in spans:
        start = positions.get(span["offset"])
        end = positions.get(span["offset"] + span["length"])
        if start is None or end is None:
            break
        out.append(escape(value[previous:start]))
        escaped = escape(value[start:end])
        if span["type"] == "custom_emoji":
            out.append(f'<tg-emoji emoji-id="{span["custom_emoji_id"]}">{escaped}</tg-emoji>')
        else:
            tag = "b" if span["type"] == "bold" else "i"
            out.append(f"<{tag}>{escaped}</{tag}>")
        previous = end
    out.append(escape(value[previous:]))
    return "".join(out) + suffix
