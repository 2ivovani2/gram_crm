from django.test import override_settings
from django.template.loader import get_template
from django.urls import reverse


@override_settings(
    TELEGRAM_BOT_USERNAME="@gramly_crm_bot",
    GRAMLY_HELLO_BOT_USERNAME="@gramly_welcome_bot",
    GRAMLY_VIEW_BOT_USERNAME="@gramly_view_bot",
)
def test_landing_promotes_hello_and_view_bots(client):
    response = client.get(reverse("landing"))

    assert response.status_code == 200
    assert response.context["bot_username"] == "gramly_crm_bot"
    assert response.context["welcome_bot_username"] == "gramly_welcome_bot"
    assert response.context["view_bot_username"] == "gramly_view_bot"
    assert b"https://t.me/gramly_welcome_bot" in response.content
    assert b"https://t.me/gramly_view_bot?start=from_landing" in response.content
    assert "Gramly — приветствия и аналитика Telegram-каналов" in response.content.decode()


def test_landing_presents_hello_and_view_without_public_crm_access(client):
    content = client.get(reverse("landing")).content.decode()

    assert "Встречайте подписчиков" in content
    assert "Понимайте канал" in content
    assert "GRAMLY HELLO" in content
    assert "GRAMLY VIEW" in content
    assert "Настроить Hello" in content
    assert "Анализировать канал" in content
    assert "Максимальный охват поста" in content
    assert "CRM" not in content
    assert "Защищено · SSO" not in content


def test_landing_embeds_all_welcome_video_lessons(client):
    content = client.get(reverse("landing")).content.decode()

    assert content.count("<video controls playsinline") == 1
    assert content.count("data-learning-lesson") == 14
    assert "Первый запуск" in content
    assert "Автоматизация и рост" in content
    assert "Аккаунт" in content
    for slug in (
        "01-podklyuchenie-bota-i-kanala",
        "02-gotovyy-shablon",
        "03-privetstvie-s-nulya",
        "04-oformlenie-soobshcheniya",
        "05-tsepochka-i-zaderzhki",
        "06-proverka-i-zapusk",
        "07-proshchalnoe-soobshchenie",
        "08-zayavki-na-vstuplenie",
        "09-baza-podpischikov",
        "10-rassylka",
        "11-rotatsiya-kanalov",
        "12-analitika",
        "13-tarif-business",
        "14-partnerskaya-programma",
    ):
        assert f"learning/{slug}.mp4" in content
        assert f"learning/{slug}.jpg" in content

    assert "connect-bot-channel.mp4" not in content
    assert "Смотреть короткий гайд" not in content


def test_crm_shell_describes_sso_instead_of_vpn_access():
    source = get_template("crm/base.html").template.source

    assert "SSO protected" in source
    assert "VPN protected" not in source


@override_settings(PUBLIC_ACCESS_GATE=True)
def test_public_access_gate_intercepts_private_hostname(client):
    response = client.get("/crm/login/", HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 403
    assert "Сначала включите" in response.content.decode()
    assert "Gramly CRM" in response.content.decode()
    assert "crm.gramly.tech/vpn-probe/" in response.content.decode()
    assert "Туннель или SSO-сессия неактивны" in response.content.decode()
    assert "Приватный маршрут не отвечает" in response.content.decode()
    assert "Проверить ещё раз" in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=True)
def test_public_access_gate_intercepts_hello_admin_root(client):
    response = client.get("/", HTTP_HOST="hello-admin.gramly.tech")

    assert response.status_code == 403
    assert "Сначала включите" in response.content.decode()
    assert "GramlyHello Control" in response.content.decode()
    assert "crm.gramly.tech/vpn-probe/" in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=True)
def test_public_access_gate_intercepts_observability_hosts(client):
    for host, service_name in (
        ("grafana.gramly.tech", "Gramly Grafana"),
        ("cluster.gramly.tech", "Gramly Cluster"),
    ):
        response = client.get("/", HTTP_HOST=host)

        assert response.status_code == 403
        assert "Сначала включите" in response.content.decode()
        assert service_name in response.content.decode()


@override_settings(PUBLIC_ACCESS_GATE=True, ALLOWED_HOSTS=["crm.gramly.tech"])
def test_public_vpn_probe_bypasses_gate_and_reports_public_runtime(client):
    response = client.get(reverse("vpn-probe"), HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 200
    assert response.json() == {"private": False}
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Cache-Control"] == "no-store"


@override_settings(PUBLIC_ACCESS_GATE=False, ALLOWED_HOSTS=["crm.gramly.tech"])
def test_private_vpn_probe_reports_private_runtime(client):
    response = client.get(reverse("vpn-probe"), HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 200
    assert response.json() == {"private": True}
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Cache-Control"] == "no-store"


@override_settings(PUBLIC_ACCESS_GATE=True, ALLOWED_HOSTS=["crm.gramly.tech"])
def test_vpn_probe_preflight_is_public_and_not_cached(client):
    response = client.options(reverse("vpn-probe"), HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 204
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Access-Control-Allow-Methods"] == "GET, OPTIONS"
    assert response["Cache-Control"] == "no-store"


@override_settings(PUBLIC_ACCESS_GATE=False, ALLOWED_HOSTS=["crm.gramly.tech"])
def test_private_access_gate_is_disabled_for_crm_runtime(client):
    response = client.get("/", HTTP_HOST="crm.gramly.tech")

    assert response.status_code == 200
    assert "Gramly — приветствия и аналитика Telegram-каналов" in response.content.decode()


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
    assert "Gramly — приветствия и аналитика Telegram-каналов" in response.content.decode()
