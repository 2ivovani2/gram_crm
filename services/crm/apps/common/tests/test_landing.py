import pytest

from django.test import override_settings
from django.template.loader import get_template
from django.urls import reverse


@pytest.fixture(autouse=True)
def no_public_price_network(monkeypatch):
    monkeypatch.setattr("apps.common.views.landing_plans", lambda: None)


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


def test_landing_prices_are_available_without_javascript(client, monkeypatch):
    monkeypatch.setattr("apps.common.views.landing_plans", lambda: {"offers": [
        {"months": 1, "days": 30, "discount": 0, "usd": "5"},
        {"months": 3, "days": 90, "discount": 5, "usd": "14.25"}], "private_available": True})
    content = client.get(reverse("landing")).content.decode()
    assert "$5" in content and "$14.25" in content
    assert "₽" not in content and "143 Stars" not in content
    assert "Банка России" not in content and "≈" not in content
    assert "Автопродление можно отключить" in content and "$15" in content
    assert 'data-price-offer="3"' in content and 'id="prices"' in content
    assert "Аналитика канала — $0" in content


@override_settings(GRAMLY_HELLO_BOT_USERNAME="@gramly_welcome_bot")
def test_landing_explains_wallet_funding_and_real_access_terms(client):
    content = client.get(reverse("landing")).content.decode()
    assert "Минимальное пополнение — 3 USDT" in content
    assert "Пополните баланс USDT" in content
    assert "Выберите доступ" in content and "Подтвердите списание" in content
    assert "30, 90, 180 или 360 дней" in content
    assert "Точную сумму списания в USDT" in content
    assert "Баланс услуг Hello, реферальные начисления Hello и баланс Partners учитываются отдельно." in content
    assert "оплаченный срок доступа сохранится" in content
    assert "раз в час, не дольше 72 часов" in content
    assert "Пополнение само по себе не покупает доступ" in content
    assert "не сумма списания в USDT" in content
    assert 'href="https://t.me/gramly_welcome_bot"' in content
    assert "startapp=subscription" not in content and "startapp=wallet" not in content
    assert "Открыть подписку" not in content


def test_landing_keeps_two_cubigator_mascots_and_current_message_limits(client):
    content = client.get(reverse("landing")).content.decode()
    assert content.count("data-brand-stage") == 2
    assert content.count("brand/cubigator-wave.png") == 2
    assert content.count("Cubigator — маскот Gramly") == 2
    assert "crocosaurus" not in content
    assert "data-mascot-animation" not in content
    assert "Встречайте <br>новых читателей." in content
    assert "до 20 на Business и Business+" in content
    assert "до 10 на Business" not in content
    assert 'class="m-hero"' in content
    assert 'data-partners-preview' in content
    assert 'data-ecosystem-demo' not in content
    assert content.count('role="tab"') == 3
    assert content.index('id="view"') < content.index('id="partners"')


@override_settings(GRAMLY_PARTNERS_BOT_USERNAME="@gramly_partners_test_bot")
def test_landing_partners_has_configured_deep_link(client):
    response = client.get(reverse("landing"))
    content = response.content.decode()
    assert response.context["partners_bot_username"] == "gramly_partners_test_bot"
    assert "https://t.me/gramly_partners_test_bot?start=from_landing" in content
    assert 'id="partners"' in content
    assert "GramlyPartners" in content
    assert "Доступ открыт" in content
    assert "закрытый тест" not in content.lower()
    assert "Оплата через Crypto Pay" in content
    assert "комплекты кружков с оплатой через Crypto Pay" in content
    assert "Пример кабинета" in content
    assert "Реальных оплат и переводов нет" not in content
    assert "покупка и выдача контента появятся на следующем этапе" not in content
    assert content.count("data-learning-lesson") == 14
    assert content.count("<video controls playsinline") == 1


@override_settings(GRAMLY_PARTNERS_BOT_USERNAME="")
def test_landing_partners_does_not_invent_a_bot_link(client):
    content = client.get(reverse("landing")).content.decode()
    assert "Ссылка временно недоступна" in content
    assert "Доступ по приглашению" not in content
    assert 'href="https://t.me/?start=from_landing"' not in content
    assert 'href="#partners"' in content
