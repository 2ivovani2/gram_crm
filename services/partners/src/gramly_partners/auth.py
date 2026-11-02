import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import Depends, HTTPException, Request
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .db import session_dependency
from .models import Owner, WebSession

SESSION_COOKIE = "gramly_partners_session"
CSRF_COOKIE = "gramly_partners_csrf"
SessionDep = Annotated[AsyncSession, Depends(session_dependency)]


def settings_dependency(request: Request) -> Settings:
    return request.app.state.settings


SettingsDep = Annotated[Settings, Depends(settings_dependency)]


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def verify_init_data(raw: str, token: str, max_age_seconds: int, now: datetime | None = None) -> dict:
    # Same Telegram HMAC protocol as Hello; no import of its singleton settings/DB.
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
        if not raw or not token or len(values) != len(pairs):
            raise ValueError
        supplied = values.pop("hash", "")
        key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, "\n".join(f"{k}={values[k]}" for k in sorted(values)).encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        auth_date = datetime.fromtimestamp(int(values["auth_date"]), UTC)
        age = ((now or datetime.now(UTC)) - auth_date).total_seconds()
        user = json.loads(values["user"])
        if age < -30 or age > max_age_seconds or int(user["id"]) <= 0:
            raise ValueError
        return user
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        raise HTTPException(401, "Откройте кабинет заново из Telegram") from None


async def create_session(session: AsyncSession, settings: Settings, init_data: str) -> tuple[dict, str, str]:
    user = verify_init_data(init_data, settings.interface_bot_token, settings.mini_app_auth_max_age_seconds)
    telegram_id = int(user["id"])
    if telegram_id not in settings.pilot_owner_ids:
        raise HTTPException(403, "GramlyPartners работает в закрытом тестовом режиме")
    values = {"telegram_id": telegram_id, "first_name": str(user.get("first_name") or "")[:256],
              "username": str(user.get("username") or "")[:64]}
    owner = (await session.execute(insert(Owner).values(**values).on_conflict_do_update(
        index_elements=[Owner.telegram_id], set_=values).returning(Owner))).scalar_one()
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    session.add(WebSession(token_hash=digest(token), owner_id=owner.id, csrf_hash=digest(csrf),
                           expires_at=datetime.now(UTC) + timedelta(seconds=settings.mini_app_session_seconds)))
    await session.commit()
    return session_payload(owner, csrf), token, csrf


def session_payload(owner: Owner, csrf: str) -> dict:
    return {"owner": {"id": owner.id, "telegram_id": owner.telegram_id, "first_name": owner.first_name,
                       "username": owner.username}, "csrf_token": csrf, "is_test": True}


async def current_owner(request: Request, session: SessionDep, settings: SettingsDep) -> Owner:
    token = request.cookies.get(SESSION_COOKIE, "")
    web = await session.get(WebSession, digest(token)) if token else None
    if not web or web.expires_at <= datetime.now(UTC):
        raise HTTPException(401, "Откройте кабинет из Telegram")
    owner = await session.get(Owner, web.owner_id)
    if not owner or owner.telegram_id not in settings.pilot_owner_ids:
        raise HTTPException(403, "Тестовый доступ недоступен")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf or not hmac.compare_digest(web.csrf_hash, digest(csrf)):
            raise HTTPException(403, "Invalid CSRF token")
        if request.headers.get("origin", "").rstrip("/") != settings.mini_app_url.rstrip("/"):
            # mini_app_url can contain a path; only the origin is compared below.
            from urllib.parse import urlsplit
            parts = urlsplit(settings.mini_app_url)
            if request.headers.get("origin", "") != f"{parts.scheme}://{parts.netloc}":
                raise HTTPException(403, "Недопустимый источник запроса")
    return owner


OwnerDep = Annotated[Owner, Depends(current_owner)]


@dataclass(frozen=True)
class AdminIdentity:
    username: str


async def current_admin(request: Request, settings: SettingsDep) -> AdminIdentity:
    try:
        peer = ip_address(request.client.host if request.client else "")
        trusted = any(peer in ip_network(cidr) for cidr in settings.trusted_proxy_cidrs)
    except ValueError:
        trusted = False
    groups = {value.strip() for value in request.headers.get("X-authentik-groups", "").replace(",", "|").split("|")}
    actor = request.headers.get("X-authentik-username", "")
    allowed = {settings.admin_group} if settings.admin_group else set(settings.admin_groups)
    supplied = request.headers.get("X-Gramly-Partners-Admin-Secret", "")
    valid_proxy = len(settings.admin_proxy_secret) >= 32 and hmac.compare_digest(
        settings.admin_proxy_secret.encode(), supplied.encode())
    if not trusted or not valid_proxy or not actor or not groups.intersection(allowed):
        raise HTTPException(403, "Требуется доступ к GramlyPartners через hello-admin")
    return AdminIdentity(actor[:200])


AdminDep = Annotated[AdminIdentity, Depends(current_admin)]


async def mutation_admin(request: Request, admin: AdminDep, settings: SettingsDep) -> AdminIdentity:
    if (request.headers.get("X-Gramly-Admin-Request") != "1"
            or request.headers.get("origin") != settings.admin_origin.rstrip("/")):
        raise HTTPException(403, "Недопустимый источник административного действия")
    return admin


MutationAdminDep = Annotated[AdminIdentity, Depends(mutation_admin)]
