from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from gramly_gateways import DESCRIPTION

from .models import Payment, Plan

BUSINESS_DISCOUNTS = {1: 0, 3: 5, 6: 10, 12: 15}


def business_quote(plan: Plan, months: int) -> dict[str, Any]:
    if months not in BUSINESS_DISCOUNTS:
        raise ValueError("Unsupported Business period")
    discount = BUSINESS_DISCOUNTS[months]
    referral_base = plan.referral_base_rub or plan.price_rub
    factor = Decimal(months) * (Decimal(100 - discount) / 100)
    return {
        "offer": "business", "months": months, "period_days": months * 30,
        "discount_percent": discount, "recurring": months == 1,
        "rub": str((plan.price_rub * factor).quantize(Decimal("0.01"), ROUND_HALF_UP)) if plan.price_rub else None,
        "xtr": int((Decimal(plan.price_xtr) * factor).quantize(Decimal("1"), ROUND_HALF_UP)) if plan.price_xtr else None,
        "referral_base_rub": str((referral_base * factor).quantize(Decimal("0.01"), ROUND_HALF_UP)) if referral_base else None,
    }


def stars_invoice_options(payment: Payment) -> dict[str, Any]:
    snapshot = getattr(payment, "purchase_snapshot", {}) or {}
    days = getattr(payment, "period_days", 30) or 30
    amount = int(getattr(payment, "original_amount", 0) or 0)
    from aiogram.types import LabeledPrice
    result: dict[str, Any] = {
        "title": DESCRIPTION, "description": DESCRIPTION,
        "payload": str(payment.checkout_token), "currency": "XTR",
        "prices": [LabeledPrice(label=f"Business · {days} дней", amount=amount)],
        "provider_token": "",
    }
    if snapshot.get("recurring", days == 30):
        result["subscription_period"] = 2_592_000
    return result
