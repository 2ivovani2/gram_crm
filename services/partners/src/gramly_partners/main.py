from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from time import perf_counter

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Histogram, make_asgi_app
from sqlalchemy import text

from .config import Settings, get_settings
from .crypto import TokenKeyring
from .db import build_session_factory
from .metrics import WEBHOOK_REQUESTS

WEBHOOK_DURATION = Histogram(
    "partners_webhook_duration_seconds", "Webhook HTTP handling time including durable admission",
    ["kind", "status"], buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)


def create_app(settings: Settings | None = None) -> FastAPI:
    from .admin_api import router as admin_router
    from .app_api import router as app_router
    from .circles_admin import router as circles_router
    from .gateway_webhooks import router as gateway_router
    from .media import router as media_router
    from .payments import router as payments_router
    from .team import router as staff_admin_router
    from .webhooks import router as webhook_router

    current = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await app.state.sessions.kw["bind"].dispose()

    app = FastAPI(title="GramlyPartners", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.settings = current
    app.state.sessions = build_session_factory(current)
    if current.circles_enabled or current.circles_admin_enabled:
        app.include_router(circles_router)
    if not current.circles_enabled:
        app.include_router(app_router)
    app.include_router(admin_router)
    app.include_router(media_router)
    app.include_router(staff_admin_router)
    app.include_router(payments_router)
    app.include_router(gateway_router)
    app.include_router(webhook_router)
    app.mount("/metrics", make_asgi_app())

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        request_id = uuid.uuid4().hex
        kind = ("crypto" if request.url.path == "/webhooks/payments/crypto" else
                "owner" if request.url.path == "/webhooks/owner" or request.url.path.startswith("/webhooks/interfaces/") else
                "client" if request.url.path.startswith("/webhooks/clients/") else None)
        started = perf_counter() if kind else None
        status_label = "500"
        try:
            try:
                response = await call_next(request)
            except Exception:
                # Never include raw exception data or request payloads in logs.
                logging.getLogger(__name__).warning("partners_request_failed request_id=%s", request_id)
                response = JSONResponse(status_code=503, content={"detail": "Сервис временно недоступен.",
                                                                 "request_id": request_id})
            response.headers["X-Request-ID"] = request_id
            code = response.status_code
            status_label = str(code) if type(code) is int and 100 <= code <= 599 else "other"
            return response
        finally:
            if kind and started is not None:
                elapsed = perf_counter() - started
                WEBHOOK_REQUESTS.labels(kind=kind, status=status_label).inc()
                WEBHOOK_DURATION.labels(kind=kind, status=status_label).observe(elapsed)

    @app.get("/api/v1/storefront")
    async def storefront() -> dict:
        username = current.interface_bot_username.lstrip("@")
        return {"enabled": current.circles_enabled,
                "url": f"https://t.me/{username}" if username else None}

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> dict[str, str]:
        try:
            TokenKeyring.parse(current.token_encryption_keys)
            if not (current.interface_bot_token and current.interface_webhook_secret
                    and (current.circles_enabled and current.interface_bot_username
                         or not current.circles_enabled and (current.public_registration_enabled or current.pilot_owner_ids)
                         and current.hello_registry_url and current.hello_registry_secret)):
                raise ValueError
            async with asyncio.timeout(2.5):
                async with app.state.sessions() as session:
                    await session.execute(text("SET LOCAL statement_timeout='2s'"))
                    table = "circles_pack" if current.circles_enabled else "partners_program"
                    await session.execute(text(f"SELECT 1 FROM {table} LIMIT 1"))
                    if current.require_synchronous_commit:
                        mode = await session.scalar(text("SHOW synchronous_commit"))
                        standbys = await session.scalar(text("SHOW synchronous_standby_names"))
                        sync = await session.scalar(text("SELECT public.partners_sync_ready()"))
                        if mode not in {"on", "remote_apply"} or not standbys or not sync:
                            raise ValueError
        except Exception as exc:
            raise HTTPException(503, "Partners не готов принимать события") from exc
        return {"status": "ready", "mode": current.default_ledger_mode}

    return app


app = create_app()


def run() -> None:
    uvicorn.run("gramly_partners.main:app", host="0.0.0.0", port=8080,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    run()
