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
def test_approved_landing_promotes_configured_hello_and_partners_equally(client):
    response = client.get(reverse("landing"))
    content = response.content.decode()
    assert response.status_code == 200
    assert content.count('href="https://t.me/hello_test_bot?startapp=dashboard"') == 2
    assert content.count('href="https://t.me/partners_test_bot?start=from_landing"') == 2
    assert content.count('href="https://t.me/view_test_bot?start=from_landing"') == 1
    assert "Gramly — Hello и Partners для вашего Telegram" in content
    assert content.count("<h1 ") == 1
    assert content.count("View") == 1
    assert "CRM" not in content and "/api/" not in content
    assert 'id="partners"' in content and 'id="hello"' in content
    assert content.count('name="gramly-faq"') == 4
    assert content.count('data-mascot="') == 3
    assert "ПРИМЕР КАБИНЕТА" in content and "ПРИМЕР ПРИВЕТСТВИЯ" in content
    assert "fonts.googleapis.com" not in content and "framerusercontent.com" not in content


@override_settings(GRAMLY_HELLO_BOT_USERNAME="", GRAMLY_PARTNERS_BOT_USERNAME="", GRAMLY_VIEW_BOT_USERNAME="")
def test_landing_does_not_invent_missing_telegram_links(client):
    content = client.get(reverse("landing")).content.decode()
    assert 'href="https://t.me/?' not in content
    assert "startapp=dashboard" not in content and "start=from_landing" not in content
    assert "Ссылка временно недоступна" in content
    assert 'href="#partners"' in content and 'href="#hello"' in content
    assert 'aria-disabled="true"' in content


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
    assert "Gramly — Hello и Partners для вашего Telegram" in response.content.decode()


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
    assert "Gramly — Hello и Partners для вашего Telegram" in response.content.decode()
