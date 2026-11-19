"""Bounded Telegram transport. Errors deliberately exclude response text and URLs."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, BinaryIO

import httpx

from .metrics import observe_operation

_TOTAL_TIMEOUT_SECONDS = 8
_VIDEO_TOTAL_TIMEOUT_SECONDS = 35
_PRECHECKOUT_TOTAL_TIMEOUT_SECONDS = 3
_MAX_RESPONSE_BYTES = 262_144


class TelegramError(Exception):
    def __init__(self, code: str, *, retry_after: int | None = None, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.ambiguous = ambiguous


def plain_payload(value: Any) -> Any:
    if isinstance(value, dict):
        result = {key: plain_payload(item) for key, item in value.items()
                  if key not in {"icon_custom_emoji_id", "style"}}
        from .circles_ui import EMOJI
        if value.get("icon_custom_emoji_id") == EMOJI["random"][0] and isinstance(result.get("text"), str):
            result["text"] = "🎰 " + result["text"]
        return result
    if isinstance(value, list):
        return [plain_payload(item) for item in value]
    if isinstance(value, str):
        return re.sub(r'<tg-emoji\s+emoji-id="\d+">(.*?)</tg-emoji>', r'\1', value, flags=re.S)
    return value


class Telegram:
    def __init__(self, client: httpx.AsyncClient, base_url: str = "https://api.telegram.org", *,
                 test_environment: bool = False, media_client: httpx.AsyncClient | None = None):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.test_environment = test_environment
        self.media_client = media_client

    async def call(self, token: str, method: str, payload: dict[str, Any] | None = None, *,
                   video: BinaryIO | None = None, profile_photo: BinaryIO | None = None) -> Any:
        started, status = time.perf_counter(), "success"
        try:
            # One deadline includes all existing definite-rejection fallbacks.
            timeout = (_PRECHECKOUT_TOTAL_TIMEOUT_SECONDS if method == "answerPreCheckoutQuery"
                       else _VIDEO_TOTAL_TIMEOUT_SECONDS if video is not None or profile_photo is not None
                       else _TOTAL_TIMEOUT_SECONDS)
            async with asyncio.timeout(timeout):
                return await self._call(token, method, payload, video=video, profile_photo=profile_photo)
        except TimeoutError as exc:
            ambiguous = method in {"sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice"}
            status = "timeout_unknown" if ambiguous else "timeout"
            raise TelegramError("telegram_transport", retry_after=5, ambiguous=ambiguous) from exc
        except TelegramError as exc:
            if isinstance(exc.__cause__, httpx.TimeoutException):
                status = "timeout_unknown" if exc.ambiguous else "timeout"
            elif exc.ambiguous:
                status = "unknown"
            else:
                status = "rate_limited" if exc.code == "telegram_cooldown" else "error"
            raise
        except asyncio.CancelledError:
            status = "cancelled_unknown" if method in {"sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice"} else "cancelled"
            raise
        except Exception:
            status = "error"
            raise
        finally:
            observe_operation(f"telegram.{method}", time.perf_counter() - started, status)

    async def _call(self, token: str, method: str, payload: dict[str, Any] | None = None, *,
                    video: BinaryIO | None = None, profile_photo: BinaryIO | None = None) -> Any:
        if not token:
            raise TelegramError("token_missing")
        request: dict[str, Any] = {"json": payload or {}}
        if video is not None:
            fields = dict(payload or {})
            if method == "sendVideoNote":
                field, filename, mime = "video_note", "circle.mp4", "video/mp4"
            elif method in {"sendPhoto", "editMessageMedia"}:
                field, filename, mime = "photo", "author", fields.pop("_photo_mime")
                if method == "editMessageMedia":
                    fields["media"] = {"type": "photo", "media": "attach://photo",
                                       "caption": fields.pop("caption"), "parse_mode": fields.pop("parse_mode")}
            else:
                raise TelegramError("unsupported_upload")
            video.seek(0)
            request = {"data": {key: value if isinstance(value, str) else json.dumps(value)
                                for key, value in fields.items()},
                       "files": {field: (filename, video, mime)}}
        elif profile_photo is not None:
            if method != "setMyProfilePhoto":
                raise TelegramError("unsupported_upload")
            request = {"data": {"photo": json.dumps({"type": "static", "photo": "attach://avatar"})},
                       "files": {"avatar": ("avatar.png", profile_photo, "image/png")}}
        try:
            async with self.client.stream("POST",
                f"{self.base_url}/bot{token}/{'test/' if self.test_environment else ''}{method}",
                **request, timeout=3 if method == "answerPreCheckoutQuery" else 35 if video is not None or profile_photo is not None else 8,
            ) as response:
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    if len(content) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise ValueError("oversized response")
                    content.extend(chunk)
                body = json.loads(content)
                if not isinstance(body, dict):
                    raise ValueError("invalid response")
        except httpx.ConnectError as exc:
            raise TelegramError("telegram_connect", retry_after=5) from exc
        except httpx.ConnectTimeout as exc:
            raise TelegramError("telegram_connect_timeout", retry_after=5) from exc
        except httpx.HTTPError as exc:
            raise TelegramError("telegram_transport", retry_after=5,
                                ambiguous=method in {"sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice"}) from exc
        except ValueError as exc:
            raise TelegramError("telegram_response", retry_after=5,
                                ambiguous=method in {"sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice"}) from exc
        if body.get("ok") is True:
            return body.get("result")
        code = body.get("error_code", response.status_code)
        if code == 429:
            delay = body.get("parameters", {}).get("retry_after", 30)
            raise TelegramError("telegram_cooldown", retry_after=min(3600, max(1, int(delay))))
        if code in {401, 404}:
            raise TelegramError("token_revoked")
        if code == 403:
            raise TelegramError("telegram_forbidden")
        description = str(body.get("description", "")).lower()
        if code == 400 and method in {"deleteMessage", "editMessageText", "editMessageReplyMarkup", "editMessageMedia"} and any(
            item in description for item in ("message to delete not found", "message is not modified")
        ):
            return True
        if code == 400 and method in {"editMessageText", "editMessageMedia", "editMessageReplyMarkup"} and any(
            item in description for item in ("message to edit not found", "message can't be edited", "there is no text", "message is not a media message")
        ):
            raise TelegramError("edit_target_missing")
        if code == 400 and any(word in description for word in (
            "wrong file identifier", "wrong remote file identifier", "file_id is invalid", "invalid file id",
            "file identifier is not specified", "file reference expired",
        )):
            raise TelegramError("telegram_file_invalid")
        if code == 400 and payload:
            plain = plain_payload(payload)
            if plain != payload and any(word in description for word in ("emoji", "parse entities", "button", "style")):
                return await self._call(token, method, plain, video=video)
            if method == "sendPhoto" and video is None and any(word in description for word in ("photo", "file", "http url")):
                return await self._call(token, "sendMessage", {
                    key: value for key, value in {**plain, "text": plain.get("caption", "")}.items()
                    if key not in {"photo", "caption"}
                })
        if isinstance(code, int) and code >= 500:
            raise TelegramError("telegram_unavailable", retry_after=5,
                                ambiguous=method in {"sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice"})
        raise TelegramError("telegram_rejected")
