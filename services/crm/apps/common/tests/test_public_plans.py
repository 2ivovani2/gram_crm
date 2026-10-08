from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from apps.common.public_plans import CACHE_KEY, landing_plans, sanitize_plans

PAYLOAD = {"plans": [{"slug": "business", "prices": {"rub": "100", "xtr": 50}, "private_secret": "omit",
                        "offers": [{"months": 3, "period_days": 90, "discount_percent": 5,
                                    "rub": "285.00", "xtr": 143, "referral_base_rub": "omit"}]}],
           "private_weekly": {"price_usd": "15.00", "period_days": 7, "manual_renewal": True}}


def test_public_prices_keep_server_totals_and_drop_other_fields():
    assert sanitize_plans(PAYLOAD) == {"offers": [{"months": 3, "days": 90, "discount": 5,
                                                 "usd": "14.25"}], "private_available": True}


@override_settings(GRAMLY_HELLO_PLANS_URL="https://hello.example/api/v1/plans")
def test_shared_cache_reuses_price_and_refuses_parallel_refresh():
    with patch("apps.common.public_plans.cache") as cache, patch("apps.common.public_plans.urlopen") as fetch:
        cache.get.return_value = {"offers": []}
        assert landing_plans() == {"offers": []}
        fetch.assert_not_called()
        cache.get.return_value = None
        cache.add.return_value = False
        assert landing_plans() is None
        fetch.assert_not_called()
        cache.add.return_value = True
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"plans":[]}'
        fetch.return_value = response
        assert landing_plans() is None
        cache.set.assert_called_once_with(CACHE_KEY, {}, timeout=300)
        fetch.assert_called_once_with("https://hello.example/api/v1/plans", timeout=2)


def test_cache_failure_never_reaches_hello():
    with patch("apps.common.public_plans.cache") as cache, patch("apps.common.public_plans.urlopen") as fetch:
        cache.get.side_effect = ConnectionError()
        assert landing_plans() is None
        fetch.assert_not_called()


def test_invalid_or_missing_amount_is_not_a_zero_price():
    for value in (None, "NaN", "-1", "bad"):
        data = {"plans": [{"slug": "business", "prices": {"rub": "100"}, "offers": [
            {"months": 1, "period_days": 30, "discount_percent": 0, "rub": value}]}]}
        with pytest.raises(ValueError):
            sanitize_plans(data)



def test_dollar_display_offers_keep_server_availability_and_invoice_amounts():
    payload = {"plans": [{"slug": "business", "prices": {"rub": "419.00"}, "offers": [
        {"months": m, "period_days": m * 30, "discount_percent": d, "rub": r}
        for m, d, r in ((1, 0, "419.00"), (3, 5, "1194.15"), (6, 10, "2262.60"), (12, 15, "4273.80"))]}]}
    assert [o["usd"] for o in sanitize_plans(payload)["offers"]] == ["5", "14.25", "27", "51"]
    assert payload["plans"][0]["offers"][0]["rub"] == "419.00"
    assert "fx" not in sanitize_plans(payload)
    payload["plans"][0]["offers"] = []
    with pytest.raises(ValueError):
        sanitize_plans(payload)
