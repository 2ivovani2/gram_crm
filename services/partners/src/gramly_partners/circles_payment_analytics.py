"""Aggregate already bounded financial facts; never query the operational payment tables here."""
from collections import defaultdict
from math import ceil


def breakdown(rows, start, end):
    groups = defaultdict(list)
    for row in rows:
        if row.provider == "manual_sbp" or not start <= row.created_at <= end:
            continue
        method = row.method or ("stars" if row.provider == "telegram_stars" else "crypto")
        groups[row.provider, method].append(row)
    result = []
    for (provider, method), orders in sorted(groups.items()):
        paid = [r for r in orders if r.status in {"paid", "refunded"}]
        net = [r for r in paid if r.status == "paid"]
        invoices = [r for r in orders if r.invoice_created or r.status in {"paid", "refunded"}]
        unfinished = any(r.status in {"queued", "creating", "pending", "invoice_unknown", "review"} for r in orders)
        durations = sorted((r.paid_at - r.created_at).total_seconds() for r in paid if r.paid_at and r.paid_at >= r.created_at)
        money = []
        for currency, attr in [("RUB", "rub_cents"), ("USD", "usd_cents"), ("XTR", "stars")]:
            selected = [r for r in net if (r.currency or ("XTR" if r.provider == "telegram_stars" else "USD")) == currency]
            if not selected:
                continue
            nominal = sum(getattr(r, attr) for r in selected)
            all_charged = all(r.charged_amount is not None for r in selected)
            all_merchant = all(r.merchant_amount is not None and r.merchant_currency == currency for r in selected)
            charged = sum(r.charged_amount for r in selected) if all_charged else None
            money.append({"currency": currency, "nominal": nominal, "charged": charged,
                          "customer_fee": charged - nominal if charged is not None else None,
                          "merchant": sum(r.merchant_amount for r in selected) if all_merchant else None})
        result.append({"provider": provider, "method": method, "attempts": len(orders), "invoices": len(invoices),
            "paid": len(paid), "refunded": sum(r.status == "refunded" for r in orders),
            "failed": sum(r.status in {"failed", "cancelled", "expired"} for r in orders),
            "review": sum(r.status in {"review", "invoice_unknown"} for r in orders),
            "conversion": 100 * len(paid) / len(invoices) if invoices and not unfinished else None,
            "confirmation_p50_seconds": durations[ceil(len(durations) * .5) - 1] if len(durations) >= 20 else None,
            "confirmation_p95_seconds": durations[ceil(len(durations) * .95) - 1] if len(durations) >= 20 else None,
            "confirmation_samples": len(durations), "money": money})
    return result
