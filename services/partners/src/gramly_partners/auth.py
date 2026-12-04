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
PERMISSIONS = frozenset({
    "content.view", "content.edit", "content.publish", "content.archive", "content.delete",
    "pricing.manage", "bots.manage", "analytics.view", "payouts.manage", "programs.manage",
    "texts.manage", "access.manage",
})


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
    if not settings.owner_allowed(telegram_id):
        raise HTTPException(403, "GramlyPartners работает в закрытом тестовом режиме")
    values = {"telegram_id": telegram_id, "first_name": str(user.get("first_name") or "")[:256],
              "username": str(user.get("username") or "")[:64]}
    owner = (await session.execute(insert(Owner).values(**values).on_conflict_do_update(
        index_elements=[Owner.telegram_id], set_=values).returning(Owner))).scalar_one()
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    session.add(WebSession(token_hash=digest(token), owner_id=owner.id, csrf_hash=digest(csrf),
                           expires_at=datetime.now(UTC) + timedelta(seconds=settings.mini_app_session_seconds)))
    await session.commit()
    return await session_view(session, settings, owner, csrf), token, csrf


def session_payload(owner: Owner, csrf: str) -> dict:
    return {"owner": {"id": owner.id, "telegram_id": owner.telegram_id, "first_name": owner.first_name,
                       "username": owner.username}, "csrf_token": csrf, "is_test": True}


async def current_principal(request: Request, session: SessionDep, settings: SettingsDep) -> Owner:
    token = request.cookies.get(SESSION_COOKIE, "")
    web = await session.get(WebSession, digest(token)) if token else None
    if not web or web.expires_at <= datetime.now(UTC):
        raise HTTPException(401, "Откройте кабинет из Telegram")
    owner = await session.get(Owner, web.owner_id)
    if not owner:
        raise HTTPException(401, "Откройте кабинет заново")
    if not settings.owner_allowed(owner.telegram_id):
        raise HTTPException(403, "Доступ отозван")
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


PrincipalDep = Annotated[Owner, Depends(current_principal)]


async def current_owner(owner: PrincipalDep, settings: SettingsDep) -> Owner:
    if not settings.owner_allowed(owner.telegram_id):
        raise HTTPException(403, "Доступ владельца недоступен")
    return owner


OwnerDep = Annotated[Owner, Depends(current_owner)]


@dataclass(frozen=True)
class AdminIdentity:
    username: str
    telegram_id: int | None = None
    permissions: frozenset[str] = frozenset()
    is_super_admin: bool = False


def require_permission(admin: AdminIdentity, permission: str) -> None:
    if permission not in admin.permissions:
        raise HTTPException(403, "Недостаточно прав для этого действия")


async def session_view(session: AsyncSession, settings: Settings, owner: Owner, csrf: str) -> dict:
    return {**session_payload(owner, csrf), "is_test": settings.default_ledger_mode == "test",
            "owner_allowed": settings.owner_allowed(owner.telegram_id),
            "permissions": [], "is_super_admin": False, "ledger_mode": settings.default_ledger_mode}


def resource_permission(path: str, method: str) -> str | None:
    resource, _, suffix = path.strip("/").partition("/")
    if resource == "circles":
        section = suffix.split("/", 1)[0]
        if section == "promotions":
            if method == "GET" and suffix not in {"promotions", "promotions/catalogue", "promotions/audit"}:
                return "analytics.view"
            return "content.view" if method == "GET" else "content.edit"
        if section == "tasks" and method == "GET" and suffix.endswith("/claims"):
            return "analytics.view"
        if section == "notifications" and method == "GET" and suffix.endswith("/recipients"):
            return "analytics.view"
        if section in {"referrals", "referral-payouts"}:
            return "analytics.view" if method == "GET" else "payouts.manage"
        if section == "customers" and method == "POST" and suffix.endswith("/grants"):
            return "access.manage"
        if section in {"customers", "purchases", "legacy", "analytics"} and method == "GET":
            return "analytics.view"
        if section == "packs" and method != "GET":
            return "pricing.manage"
        if section == "emoji" and method == "GET":
            return "content.view"
        if section == "task-channels":
            return "content.view" if method == "GET" else "content.edit"
        if section in {"authors", "clips", "packs", "tasks", "notifications", "categories"}:
            return "content.view" if method == "GET" else "content.edit"
        raise HTTPException(403, "Административное действие недоступно")
    if resource == "session":
        return None
    if resource in {"members"}:
        return "access.manage"
    if resource in {"summary", "owners", "sales"}:
        return "analytics.view"
    if resource == "bots":
        return "bots.manage"
    if resource == "payouts":
        return "analytics.view" if method == "GET" else "payouts.manage"
    if resource in {"catalog", "assignments", "cycles", "notifications"}:
        if path.endswith("/price"):
            return "pricing.manage"
        return "content.edit" if method == "POST" else "content.view"
    if resource == "media":
        return "content.view" if method in {"GET", "HEAD"} else "content.edit"
    if resource in {"programs", "faq"}:
        return ("programs.manage" if resource == "programs" else "texts.manage")
    if resource == "settings":
        return "pricing.manage"
    if resource == "mock":
        return "payouts.manage"
    raise HTTPException(403, "Административное действие недоступно")


async def current_admin(request: Request, settings: SettingsDep, session: SessionDep) -> AdminIdentity:
    if not request.url.path.startswith("/api/admin/v1/partners/"):
        raise HTTPException(403, "Администрирование доступно только через hello-admin")
    identity = await sso_identity(request, settings, session)
    suffix = request.url.path.removeprefix("/api/admin/v1/partners")
    if not identity or not identity.permissions:
        raise HTTPException(403, "Требуется доступ через hello-admin")
    resource = suffix.strip("/").split("/", 1)[0]
    if settings.circles_enabled and resource not in {"session", "circles", "media", "payouts"}:
        raise HTTPException(410, "Партнёрский режим закрыт")
    if request.method == "GET" and (
        (suffix == "/circles/packs" and "pricing.manage" in identity.permissions)
        or (resource == "programs" and "bots.manage" in identity.permissions)
        or (resource == "payouts" and "payouts.manage" in identity.permissions)
        or (resource == "notifications" and bool(identity.permissions.intersection({"analytics.view", "payouts.manage"})))
        or (resource == "bots" and bool(identity.permissions.intersection({"content.view", "analytics.view"})))
    ):
        return identity
    permission = resource_permission(suffix, request.method)
    if permission:
        require_permission(identity, permission)
    return identity


async def sso_identity(request: Request, settings: Settings, session: AsyncSession) -> AdminIdentity | None:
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
    if len(actor) > 200:
        raise HTTPException(403, "Недопустимая учётная запись")
    protected = bool(groups.intersection(settings.super_admin_sso_groups) or (
        settings.super_admin_sso_username and actor == settings.super_admin_sso_username))
    return AdminIdentity(actor, None, PERMISSIONS, protected)


AdminDep = Annotated[AdminIdentity, Depends(current_admin)]


async def mutation_admin(request: Request, admin: AdminDep, settings: SettingsDep) -> AdminIdentity:
    if (request.headers.get("X-Gramly-Admin-Request") != "1"
            or request.headers.get("origin") != settings.admin_origin.rstrip("/")):
        raise HTTPException(403, "Недопустимый источник административного действия")
    return admin


MutationAdminDep = Annotated[AdminIdentity, Depends(mutation_admin)]
