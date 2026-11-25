from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from gramly_partners.circles_payment_analytics import breakdown

NOW = datetime(2026, 11, 25, tzinfo=UTC)


def fact(**changes):
    return SimpleNamespace(**{**dict(provider="cispay", method="sbp", created_at=NOW, paid_at=NOW + timedelta(seconds=30),
        confirmed_at=NOW + timedelta(seconds=30), payment_status=None,
        status="paid", currency="RUB", rub_cents=10000, usd_cents=0, stars=0, charged_amount=10600,
        merchant_amount=10000, merchant_currency="RUB", invoice_created=True), **changes})


def test_refunds_exclude_net_revenue_and_manual_grants_are_not_money():
    result = breakdown([fact(), fact(status="refunded"), fact(provider="manual_sbp")], NOW, NOW + timedelta(days=1))[0]
    assert (result["attempts"], result["paid"], result["refunded"], result["conversion"]) == (2, 2, 1, 100)
    assert result["money"] == [{"currency": "RUB", "nominal": 10000, "charged": 10600, "customer_fee": 600, "merchant": 10000}]
    assert result["confirmation_p95_seconds"] is None


def test_pending_unknown_fees_and_currencies_stay_separate():
    rows = [fact(charged_amount=None, merchant_amount=None), fact(status="pending", paid_at=None),
            fact(provider="bigpay", method="stripe", currency="USD", usd_cents=500, rub_cents=0,
                 charged_amount=600, merchant_amount=500, merchant_currency="USD")]
    result = breakdown(rows, NOW, NOW + timedelta(days=1))
    stripe, sbp = result
    assert stripe["money"][0]["nominal"] == 500 and stripe["money"][0]["currency"] == "USD"
    assert sbp["conversion"] is None and sbp["money"][0]["customer_fee"] is None
    assert sbp["money"][0]["merchant"] is None


def test_confirmation_quantiles_need_twenty_observations_and_period_is_bounded():
    result = breakdown([fact(confirmed_at=NOW + timedelta(seconds=i)) for i in range(1, 21)] +
                       [fact(created_at=NOW-timedelta(days=1))], NOW, NOW + timedelta(days=1))[0]
    assert result["confirmation_samples"] == 20
    assert result["confirmation_p50_seconds"] == 10 and result["confirmation_p95_seconds"] == 19


def test_paid_and_refunded_money_are_independent_of_fulfillment_review():
    result = breakdown([fact(status="review", payment_status="paid"),
                        fact(status="review", payment_status="refunded")], NOW, NOW + timedelta(days=1))[0]
    assert (result["paid"], result["refunded"], result["review"], result["conversion"]) == (2, 1, 2, 100)
    assert result["money"][0]["nominal"] == 10000


def test_provider_payment_time_is_not_a_service_confirmation_measurement():
    result = breakdown([fact(confirmed_at=None) for _ in range(20)], NOW, NOW + timedelta(days=1))[0]
    assert result["paid"] == 20 and result["confirmation_samples"] == 0
    assert result["confirmation_p50_seconds"] is result["confirmation_p95_seconds"] is None


@pytest.mark.parametrize("state", ["created", "queued", "fallback", "creating", "binding", "pending", "invoice_unknown", "review"])
def test_unfinished_invoice_conversion_is_unknown(state):
    result = breakdown([fact(status=state, payment_status=state, confirmed_at=None, paid_at=None)], NOW, NOW + timedelta(days=1))[0]
    assert result["conversion"] is None
