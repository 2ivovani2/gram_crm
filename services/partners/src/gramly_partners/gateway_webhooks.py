import json

from fastapi import APIRouter, HTTPException, Request
from gramly_gateways import GatewayError, signature_valid
from gramly_gateways.webhooks import body, wake

from .gateway_models import GatewayCheckout

router = APIRouter()


@router.post("/internal/payments/cispay/events")
async def notification(request: Request):
    settings = request.app.state.settings
    try:
        raw = await body(request)
        if not signature_valid(settings.gateway_relay_secret, raw, request.headers.get("X-Gramly-Gateway-Signature", "")):
            raise GatewayError("invalid_relay_signature")
        hint = json.loads(raw)
        if hint.get("is_test") is not settings.gateway_test:
            raise GatewayError("invalid_relay_environment")
        async with request.app.state.sessions() as session, session.begin():
            found = await wake(session, GatewayCheckout, hint, prefix="c_")
    except (GatewayError, ValueError, AttributeError):
        raise HTTPException(403, "Invalid payment notification") from None
    if not found:
        raise HTTPException(409, "Checkout not admitted")
    return {"accepted": True}
