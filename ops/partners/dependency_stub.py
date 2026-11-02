"""Closed-staging-only Telegram/Hello fixtures. No real messages or payments."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LOCK = threading.Lock()
STATE = {"mode": "normal", "calls": 0, "message_id": 0, "webhooks": {}}
MODES = {"normal", "telegram_429", "telegram_500", "telegram_401", "telegram_timeout",
         "hello_busy", "registry_busy"}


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
        elif method in {"sendMessage", "sendPhoto", "editMessageText"}:
            STATE["message_id"] += 1
            result = {"message_id": STATE["message_id"], "date": int(time.time()),
                      "chat": {"id": payload.get("chat_id", 1), "type": "private"}}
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
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 65536:
                self.reply(413, {"ok": False})
                return
            payload = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(payload, dict):
                raise TypeError
            path = urlsplit(self.path).path
            if path == "/control":
                mode = payload.get("mode")
                if mode not in MODES:
                    raise ValueError
                with LOCK:
                    STATE["mode"] = mode
                self.reply(200, {"is_test": True, "mode": mode})
                return
            prefix, identity, method = path.strip("/").split("/")
            if prefix != "telegram" or not identity.startswith("bot"):
                raise ValueError
            bot_id = int(identity[3:].split(":", 1)[0])
            if bot_id <= 0:
                raise ValueError
            code, body = telegram_reply(bot_id, method, payload)
            self.reply(code, body)
        except (ValueError, TypeError):
            self.reply(400, {"ok": False, "error_code": 400})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
