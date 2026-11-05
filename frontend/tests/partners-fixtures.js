import { expect } from "@playwright/test";

const origin = process.env.WELCOME_CATALOG_TEST_URL;
const mediaId = "550e8400-e29b-41d4-a716-446655440000";
const bot = {
  id: 7,
  telegram_id: 123,
  username: "test_bot",
  title: "Очень длинное название тестового Telegram-бота для проверки переноса",
  status: "active",
  program_id: 1,
  program_name: "Кружки",
  revision: 2,
  last_error_code: null,
};
const totals = {
  sales_count: 2,
  sales_usd: "100.00",
  owner_income_usd: "72.00",
  conversion_percent: "50.00",
  started_users: 4,
  buyers: 2,
};
const dashboard = {
  is_test: true,
  currency: "USD",
  period: {
    date_from: "2026-11-01",
    date_to: "2026-11-30",
    timezone: "Europe/Moscow",
  },
  today: totals,
  totals,
  balance: { available_usd: "72.00", reserved_usd: "0.00" },
  bots_count: 1,
  series: [
    {
      date: "2026-11-01",
      sales_usd: "50.00",
      owner_income_usd: "36.00",
      conversion_percent: "50.00",
    },
    {
      date: "2026-11-02",
      sales_usd: "100.00",
      owner_income_usd: "72.00",
      conversion_percent: "50.00",
    },
  ],
};
const pageOf = (items) => ({
  items,
  total: items.length,
  page: 1,
  page_size: 25,
});
async function setup(page, { theme = "dark", routeOverride, session, expectGate = false } = {}) {
  await page.route("https://fonts.googleapis.com/**", (r) =>
    r.fulfill({ contentType: "text/css", body: "" }),
  );
  await page.addInitScript(
    ({ theme }) => {
      window.Telegram = {
        WebApp: {
          initData: "signed-test-fixture",
          colorScheme: theme,
          ready() {},
          expand() {},
        },
      };
    },
    { theme },
  );
  await page
    .context()
    .addCookies([
      { name: "gramly_partners_csrf", value: "partners-csrf", url: origin },
    ]);
  await page.route("**/api/v1/**", async (r) => {
    const path = new URL(r.request().url()).pathname.replace("/api/v1", "");
    if (routeOverride && (await routeOverride(r, path))) return;
    let json = {};
    if (path === "/session/telegram")
      json = {
        owner: {
          id: 1,
          telegram_id: 42,
          first_name: "Александр",
          username: "owner",
        },
        csrf_token: "partners-csrf",
        is_test: true,
        owner_allowed: true,
        permissions: [],
        is_super_admin: false,
        ledger_mode: "test",
        ...session,
      };
    else if (path === "/required-channel" || path === "/required-channel/check") json = {allowed:true,title:"Gramly",url:"https://t.me/gramly_news",temporarily_unavailable:false};
    else if (path === "/bots") json = { items: [bot] };
    else if (path === "/dashboard") json = dashboard;
    else if (path === "/programs")
      json = {
        items: [
          {
            id: 1,
            name: "Кружки",
            slug: "circles",
            category: { name: "Adult 18+", slug: "adult" },
            revision: 1,
            is_available: true,
          },
        ],
      };
    else if (path === "/sales")
      json = pageOf([
        {
          id: 1,
          created_at: "2026-11-02T10:00:00Z",
          bot_id: 7,
          bot_title: bot.title,
          program_name: "Кружки",
          buyer_username: "buyer",
          provider: "mock",
          original_currency: "USD",
          original_amount: "100.00",
          valuation_kind: "test",
          rate_snapshot: {},
          gross_usd: "100.00",
          gateway_fee_usd: "4.00",
          owner_income_usd: "72.00",
          platform_income_usd: "24.00",
          status: "confirmed",
          is_test: true,
        },
      ]);
    else if (path === "/payouts") json = pageOf([]);
    else if (path === "/faq")
      json = {
        items: [
          {
            id: 1,
            question: "Как подключить бота?",
            answer:
              "Создайте отдельного бота в BotFather. <script>Это обычный текст.</script>",
            revision: 1,
          },
        ],
      };
    else if (path.includes("/actions"))
      json = { ...bot, status: "paused", revision: 3 };
    return r.fulfill({ json });
  });
  await page.goto(`${origin}/partners.html`);
  await expect(
    page.getByRole("heading", {
      name: expectGate ? "Подпишитесь на новости Gramly" : "Привет, Александр!",
      exact: true,
    }),
  ).toBeVisible();
}
function nav(page, name) {
  return page
    .getByRole("navigation", { name: "Разделы кабинета" })
    .isVisible()
    .then((desktop) =>
      desktop
        ? page
            .getByRole("navigation", { name: "Разделы кабинета" })
            .getByRole("button", { name, exact: true })
        : ["Продажи", "Выплаты", "FAQ"].includes(name)
          ? page
              .getByRole("navigation", { name: "Основная навигация" })
              .getByRole("button", { name: "Ещё", exact: true })
          : page
              .getByRole("navigation", { name: "Основная навигация" })
              .getByRole("button", { name, exact: true }),
    );
}
async function go(page, name) {
  const control = await nav(page, name);
  await control.click();
  if (
    ["Продажи", "Выплаты", "FAQ"].includes(name) &&
    (await page.getByRole("heading", { name: "Ещё", exact: true }).isVisible())
  )
    await page.getByRole("button", { name: `${name} →`, exact: true }).click();
}

export { origin, mediaId, bot, totals, dashboard, pageOf, setup, go };
