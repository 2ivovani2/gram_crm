"""Closed-staging-only Telegram/Hello fixtures. No real messages or payments."""
from __future__ import annotations

import json
import re
import threading
import time
from email import policy
from email.parser import BytesHeaderParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LOCK = threading.Lock()
STATE = {"mode": "normal", "calls": 0, "message_id": 0, "webhooks": {}}
MODES = {"normal", "telegram_429", "telegram_500", "telegram_401", "telegram_timeout",
         "hello_busy", "registry_busy"}
MAX_FORM_BYTES = 65536
MAX_VIDEO_BYTES = 20 * 1024 * 1024
MAX_MULTIPART_BYTES = MAX_VIDEO_BYTES + MAX_FORM_BYTES


class PayloadTooLarge(ValueError):
    pass


def parse_payload(content_type: str, body: bytes) -> dict:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        if len(body) > MAX_FORM_BYTES:
            raise PayloadTooLarge
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    if len(body) > MAX_MULTIPART_BYTES:
        raise PayloadTooLarge
    if len(content_type) > 512 or "\r" in content_type or "\n" in content_type:
        raise ValueError
    parser = BytesHeaderParser(policy=policy.default)
    headers = parser.parsebytes(b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n")
    boundary = headers.get_boundary() or ""
    if headers.defects or not re.fullmatch(r"[0-9A-Za-z'()+_,./:=? -]{1,70}", boundary) or boundary.endswith(" "):
        raise ValueError
    marker = b"--" + boundary.encode("ascii")
    if not body.startswith(marker + b"\r\n"):
        raise ValueError
    # Only MIME headers are decoded; video stays binary, bounded, and request-local.
    parts = body[len(marker) + 2:].split(b"\r\n" + marker, 17)
    if len(parts) > 17 or parts[-1] not in {b"--", b"--\r\n"}:
        raise ValueError
    payload, video_size = {}, None
    for index, part in enumerate(parts[:-1]):
        start = 0 if index == 0 else 2
        if index and not part.startswith(b"\r\n"):
            raise ValueError
        end = part.find(b"\r\n\r\n", start, start + 8196)
        if end < 0:
            raise ValueError
        headers = parser.parsebytes(part[start:end] + b"\r\n\r\n")
        name = headers.get_param("name", header="content-disposition")
        if (headers.defects or headers.get_content_disposition() != "form-data"
                or not isinstance(name, str) or not name or name in payload):
            raise ValueError
        size = len(part) - end - 4
        if name == "video_note":
            if not headers.get_filename() or headers.get_content_type() != "video/mp4" or size == 0:
                raise ValueError
            if size > MAX_VIDEO_BYTES:
                raise PayloadTooLarge
            video_size, payload[name] = size, "staging-upload"
        else:
            if headers.get_filename():
                raise ValueError
            if size > MAX_FORM_BYTES:
                raise PayloadTooLarge
            text = part[end + 4:].decode("utf-8")
            try:
                payload[name] = json.loads(text)
            except ValueError:
                payload[name] = text
    if video_size is None:
        raise ValueError
    if len(body) - video_size > MAX_FORM_BYTES:
        raise PayloadTooLarge
    return payload


def telegram_reply(bot_id: int, method: str, payload: dict) -> tuple[int, dict]:
    with LOCK:
        STATE["calls"] += 1
        mode = STATE["mode"]
        if mode == "telegram_429":
            return 429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 2}}
        if mode in {"telegram_500", "telegram_401"}:
            code = 500 if mode == "telegram_500" else 401
            return code, {"ok": False, "error_code": code}
        if method == "getMe":
            result = {"id": bot_id, "is_bot": True, "first_name": "Staging bot",
                      "username": f"partners_staging_{bot_id}_bot"}
        elif method == "setWebhook":
            STATE["webhooks"][bot_id] = str(payload.get("url", ""))
            result = True
        elif method == "deleteWebhook":
            STATE["webhooks"].pop(bot_id, None)
            result = True
        elif method == "getWebhookInfo":
            result = {"url": STATE["webhooks"].get(bot_id, ""), "pending_update_count": 0}
        elif method == "createInvoiceLink":
            result = "https://t.me/$gramly_partners_staging_invoice"
        elif method in {"sendMessage", "sendPhoto", "sendVideoNote", "editMessageText"}:
            STATE["message_id"] += 1
            result = {"message_id": STATE["message_id"], "date": int(time.time()),
                      "chat": {"id": payload.get("chat_id", 1), "type": "private"}}
            if method == "sendVideoNote":
                result["video_note"] = {"file_id": "staging-video-note", "file_unique_id": "staging-video-note",
                                        "length": 240, "duration": 1}
        else:
            result = True
    if mode == "telegram_timeout":
        time.sleep(10)
    return 200, {"ok": True, "result": result}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        # Tokens appear in Telegram request paths; never use HTTP access logging.
        return

    def reply(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self.reply(200, {"ok": True, "is_test": True})
        elif path.startswith("/registry/"):
            self.reply(200, {"registered": STATE["mode"] == "registry_busy"})
        elif path == "/pressure":
            value = "1" if STATE["mode"] == "hello_busy" else "0"
            self.reply(200, {"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {}, "value": [int(time.time()), value]},
            ]}})
        elif path == "/control":
            self.reply(200, {"is_test": True, "mode": STATE["mode"], "calls": STATE["calls"]})
        else:
            self.reply(404, {"ok": False})

    def do_POST(self) -> None:
        try:
            path = urlsplit(self.path).path
            method, bot_id = "", 0
            if path != "/control":
                segments = path.strip("/").split("/")
                if len(segments) == 4 and segments[2] == "test":
                    segments.pop(2)
                prefix, identity, method = segments
                if prefix != "telegram" or not identity.startswith("bot"):
                    raise ValueError
                bot_id = int(identity[3:].split(":", 1)[0])
                if bot_id <= 0:
                    raise ValueError
            content_type = self.headers.get("Content-Type", "")
            multipart = content_type.split(";", 1)[0].strip().lower() == "multipart/form-data"
            if multipart and method != "sendVideoNote":
                raise ValueError
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > (MAX_MULTIPART_BYTES if multipart else MAX_FORM_BYTES):
                raise PayloadTooLarge
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError
            payload = parse_payload(content_type, body)
            if path == "/control":
                mode = payload.get("mode")
                if mode not in MODES:
                    raise ValueError
                with LOCK:
                    STATE["mode"] = mode
                self.reply(200, {"is_test": True, "mode": mode})
                return
            code, body = telegram_reply(bot_id, method, payload)
            self.reply(code, body)
        except PayloadTooLarge:
            self.reply(413, {"ok": False, "error_code": 413})
        except (ValueError, TypeError):
            self.reply(400, {"ok": False, "error_code": 400})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
