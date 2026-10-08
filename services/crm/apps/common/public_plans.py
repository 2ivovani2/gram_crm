"""Bounded public pricing read; shared cache failure never reaches Hello."""
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.request import urlopen

from django.conf import settings
from django.core.cache import caches

cache = caches["landing_prices"]

CACHE_KEY = "gramly:landing:plans:usd:v3"


def _amount(value):
    try:
        amount = Decimal(str(value))
        return str(amount) if amount.is_finite() and amount > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def sanitize_plans(payload):
    plans = payload.get("plans") if isinstance(payload, dict) else None
    if not isinstance(plans, list):
        raise ValueError("Invalid public plans")
    business = next((p for p in plans if isinstance(p, dict) and p.get("slug") == "business"), None)
    if not business or not isinstance(business.get("offers"), list):
        raise ValueError("Business is unavailable")
    prices = business.get("prices", {})
    offers = []
    for row in business["offers"]:
        if not isinstance(row, dict) or type(row.get("months")) is not int or row["months"] not in (1, 3, 6, 12):
            continue
        months = row["months"]
        if row.get("period_days") != months * 30 or row.get("discount_percent") != {1: 0, 3: 5, 6: 10, 12: 15}[months]:
            continue
        rub = _amount(row.get("rub")) if prices.get("rub") else None
        xtr = row.get("xtr") if prices.get("xtr") and type(row.get("xtr")) is int and row["xtr"] > 0 else None
        if rub is not None or xtr is not None:
            amount = (Decimal("5") * months * (Decimal("100") - row["discount_percent"]) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            usd = format(amount, "f").rstrip("0").rstrip(".")
            offers.append({"months": months, "days": months * 30, "discount": row["discount_percent"],
                           "usd": usd})
    if not offers:
        raise ValueError("No available price")
    private = payload.get("private_weekly")
    private_available = isinstance(private, dict) and _amount(private.get("price_usd")) == "15.00" and private.get("period_days") == 7 and private.get("manual_renewal") is True
    return {"offers": sorted(offers, key=lambda p: p["months"]), "private_available": private_available}


def landing_plans():
    try:
        saved = cache.get(CACHE_KEY)
        if saved is not None:
            return saved or None
        # Keep the short lease until expiration, including an upstream failure.
        if not cache.add(CACHE_KEY + ":refresh", True, timeout=10):
            return None
    except Exception:
        return None
    try:
        with urlopen(settings.GRAMLY_HELLO_PLANS_URL, timeout=2) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Public plans response too large")
        result = sanitize_plans(json.loads(raw))
    except Exception:
        result = {}
    try:
        cache.set(CACHE_KEY, result, timeout=300)
    except Exception:
        return None
    return result or None
