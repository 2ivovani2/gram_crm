import pytest

from django.test import override_settings
from django.template.loader import get_template
from django.urls import reverse


@pytest.fixture(autouse=True)
def no_public_price_network(monkeypatch):
    monkeypatch.setattr("apps.common.views.landing_plans", lambda: None)


@override_settings(
    GRAMLY_HELLO_BOT_USERNAME="@hello_test_bot",
    GRAMLY_PARTNERS_BOT_USERNAME="@partners_test_bot",
    GRAMLY_VIEW_BOT_USERNAME="@view_test_bot",
)
def test_landing_promotes_hello_without_partners(client):
    response = client.get(reverse("landing"))
    content = response.content.decode()
    assert response.status_code == 200
    assert content.count('href="https://t.me/hello_test_bot?startapp=dashboard"') == 2
    assert 'id="partners"' not in content and "GramlyPartners" not in content
    assert content.count('href="https://t.me/view_test_bot?start=from_landing"') == 2
    assert "Gramly — Hello и View для Telegram" in content
    assert content.count("<h1 ") == 1
    assert 'id="view"' in content
    assert 'id="learn"' in content and 'id="prices"' in content
    assert content.count("data-learning-lesson ") == 14
    assert "14-partnerskaya-programma.mp4" in content
    assert "CRM" not in content and "/api/" not in content
    assert 'id="hello"' in content
    assert content.count('name="gramly-faq"') == 3
    assert content.count('data-mascot="') == 2
    assert "ПРИМЕР ПРИВЕТСТВИЯ" in content
    assert 'href="/privacy/"' in content
    assert 'href="/terms/"' in content
    assert "fonts.googleapis.com" not in content and "framerusercontent.com" not in content


@override_settings(GRAMLY_HELLO_BOT_USERNAME="", GRAMLY_PARTNERS_BOT_USERNAME="", GRAMLY_VIEW_BOT_USERNAME="")
def test_landing_does_not_invent_missing_telegram_links(client):
    content = client.get(reverse("landing")).content.decode()
    assert 'href="https://t.me/?' not in content
    assert "startapp=dashboard" not in content and "start=from_landing" not in content
    assert "Ссылка временно недоступна" in content
    assert 'href="#hello"' in content
    assert 'aria-disabled="true"' in content


def test_landing_prices_follow_available_offers_and_fail_closed(client, monkeypatch):
    content = client.get(reverse("landing")).content.decode()
    assert "Актуальная цена в боте" in content
    assert 'class="g-price-offers"' not in content
    monkeypatch.setattr("apps.common.views.landing_plans", lambda: {
        "offers": [{"months": 3, "usd": "14.25", "discount": 5}],
    })
    content = client.get(reverse("landing")).content.decode()
    assert "14.25 USD" in content and "3 мес." in content
    assert "−5%" in content
    assert "Актуальная цена в боте" not in content


def test_all_learning_media_still_exist():
    from django.conf import settings
    from apps.common.views import LEARNING_VIDEOS

    assert len(LEARNING_VIDEOS) == 14
    for slug, *_ in LEARNING_VIDEOS:
        for extension in ("mp4", "jpg"):
            assert (settings.BASE_DIR / "static" / "learning" / f"{slug}.{extension}").is_file()


def test_crm_shell_describes_sso_instead_of_vpn_access():
    source = get_template("crm/base.html").template.source

    assert "SSO protected" in source
    assert "VPN protected" not in source


@override_settings(PUBLIC_ACCESS_GATE=True)
def test_public_surface_rejects_private_hosts_without_vpn_gate(client):
    for host in ("crm.gramly.tech", "hello-admin.gramly.tech", "grafana.gramly.tech", "cluster.gramly.tech"):
        response = client.get("/", HTTP_HOST=host)
        assert response.status_code == 404
        assert "Здесь ничего нет" in response.content.decode()
        assert "NetBird" not in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=False, ALLOWED_HOSTS=["crm.gramly.tech"])
def test_private_access_gate_is_disabled_for_crm_runtime(client):
    response = client.get("/", HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 200
    assert "Gramly — Hello и View для Telegram" in response.content.decode()


@override_settings(DEBUG=False, ALLOWED_HOSTS=["gramly.tech"])
def test_custom_not_found_page(client):
    response = client.get("/definitely-missing/", HTTP_HOST="gramly.tech")

    assert response.status_code == 404
    assert "Здесь ничего нет" in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=True)
def test_public_surface_returns_branded_404_for_private_paths(client):
    response = client.get("/crm/login/", HTTP_HOST="gramly.tech")

    assert response.status_code == 404
    assert "Здесь ничего нет" in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=True, ALLOWED_HOSTS=["gramly.tech"])
def test_public_surface_keeps_landing_available(client):
    response = client.get("/", HTTP_HOST="gramly.tech")

    assert response.status_code == 200
    assert "Gramly — Hello и View для Telegram" in response.content.decode()



@override_settings(PUBLIC_ACCESS_GATE=True, ALLOWED_HOSTS=["gramly.tech", "crm.gramly.tech"])
def test_hello_policy_public_without_opening_private_paths(client):
    privacy = reverse("hello-privacy")
    response = client.get(privacy, HTTP_HOST="gramly.tech")

    assert response.status_code == 200
    content = response.content.decode()
    assert "Политика конфиденциальности — Gramly Hello" in content
    assert 'rel="canonical" href="https://gramly.tech/privacy/"' in content
    assert "https://t.me/gramlymanager" in content
    assert client.get(privacy, HTTP_HOST="crm.gramly.tech").status_code == 404
    assert client.get(f"{privacy}private/", HTTP_HOST="gramly.tech").status_code == 404

    terms = reverse("hello-terms")
    response = client.get(terms, HTTP_HOST="gramly.tech")
    content = response.content.decode()
    assert response.status_code == 200
    assert 'rel="canonical" href="https://gramly.tech/terms/"' in content
    assert 'href="https://t.me/gramlysup"' in content and 'href="/privacy/"' in content
    assert client.get(terms, HTTP_HOST="crm.gramly.tech").status_code == 404
    assert client.get(f"{terms}private/", HTTP_HOST="gramly.tech").status_code == 404
