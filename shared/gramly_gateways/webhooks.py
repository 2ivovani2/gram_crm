"""Signed webhook hints only wake authenticated provider reconciliation; they never grant a purchase."""
import hashlib
import hmac
import json
import re
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .client import GatewayError, signature_valid
from .schema import utcnow


async def body(request: Any) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > 16384:
            raise GatewayError("webhook_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def cis_hint(settings: Any, raw: bytes, signature: str) -> dict[str, Any]:
    if not signature_valid(settings.gateway_cispay_api_key, raw, signature):
        raise GatewayError("webhook_signature_invalid")
    try:
        data = json.loads(raw)
        if data.get("store_id") != settings.gateway_cispay_shop_id or type(data.get("is_sandbox")) is not bool:
            raise ValueError
        if data["is_sandbox"] != settings.gateway_test:
            raise ValueError
        order = data.get("order_id", "")
        if not isinstance(order, str) or not re.fullmatch(r"[hc]_[0-9a-f]{32}", order):
            raise ValueError
        if data.get("status") not in {"PENDING", "PAID", "FAILED", "EXPIRED", "REFUNDED"}:
            raise ValueError
        return {"order_id": order, "status": data["status"], "is_test": data["is_sandbox"]}
    except (ValueError, TypeError, AttributeError):
        raise GatewayError("webhook_payload_invalid") from None


async def wake(session: Any, Model: Any, hint: dict[str, Any], *, prefix: str) -> bool:
    order = hint.get("order_id", "")
    if not isinstance(order, str) or not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", order):
        raise GatewayError("webhook_order_invalid")
    row = await session.scalar(select(Model).where(Model.id == order[2:], Model.provider == "cispay",
        Model.is_test == hint.get("is_test")).with_for_update())
    if row and row.status != "refunded":
        row.due_at = utcnow()
        if row.external_id:
            row.status = "pending"
        elif row.status in {"review", "failed", "expired"}:
            row.status = "creating"
    return row is not None


async def admit(session: Any, Checkout: Any, Signal: Any, settings: Any, raw: bytes, signature: str) -> None:
    hint = cis_hint(settings, raw, signature)
    key = hashlib.sha256(json.dumps(hint, sort_keys=True).encode()).hexdigest()
    await session.execute(insert(Signal).values(id=key, **hint).on_conflict_do_update(
        index_elements=[Signal.id], set_={"due_at": utcnow(), "delivered_at": None}))
    if hint["order_id"].startswith("h_") and await wake(session, Checkout, hint, prefix="h_"):
        signal = await session.get(Signal, key)
        signal.delivered_at = utcnow()


async def relay(sessions: Any, Signal: Any, settings: Any, client: Any) -> bool:
    if not settings.gateway_relay_url or not settings.gateway_relay_secret:
        return False
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Signal).where(Signal.delivered_at.is_(None),
            Signal.order_id.startswith("c_"), Signal.due_at <= utcnow())
            .order_by(Signal.due_at).with_for_update(skip_locked=True).limit(1))
        if row is None:
            return False
        identifier = row.id
        data = {"order_id": row.order_id, "status": row.status, "is_test": row.is_test}
        row.due_at = utcnow() + timedelta(seconds=60)
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(settings.gateway_relay_secret.encode(), raw, hashlib.sha256).hexdigest()
    response = await client.post(settings.gateway_relay_url, content=raw,
        headers={"Content-Type": "application/json", "X-Gramly-Gateway-Signature": signature},
        timeout=5, follow_redirects=False)
    if response.status_code == 200:
        async with sessions() as session, session.begin():
            row = await session.get(Signal, identifier, with_for_update=True)
            row.delivered_at = utcnow()
    return True
