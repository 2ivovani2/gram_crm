import { createHmac } from "node:crypto";
import { test, expect } from "@playwright/test";

const apiOrigin = process.env.PARTNERS_API_TEST_URL;
const uiOrigin = process.env.WELCOME_CATALOG_TEST_URL;
test.skip(
  !apiOrigin || !uiOrigin,
  "Requires a seeded isolated Partners HTTP API and local Vite",
);

function loopback(value) {
  const url = new URL(value);
  if (!["127.0.0.1", "localhost", "[::1]"].includes(url.hostname))
    throw new Error("This test is restricted to isolated local services");
  return url.origin;
}
function signedInitData() {
  const values = new URLSearchParams({
    auth_date: String(Math.floor(Date.now() / 1000)),
    user: JSON.stringify({
      id: Number(process.env.PARTNERS_API_TEST_USER_ID || 101),
      first_name: "Owner",
      username: "partners_test_owner",
    }),
  });
  const secret = createHmac("sha256", "WebAppData")
    .update(process.env.PARTNERS_API_TEST_BOT_TOKEN || "123456:test-only")
    .digest();
  const check = [...values.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${key}=${value}`)
    .join("\n");
  values.set("hash", createHmac("sha256", secret).update(check).digest("hex"));
  return values.toString();
}
const cents = (value) => BigInt(value.replace(".", ""));

test("real API session, dashboard, history and ambiguous payout retry", async ({
  page,
}) => {
  const api = loopback(apiOrigin),
    ui = loopback(uiOrigin);
  const initData = signedInitData();
  await page.addInitScript(
    ({ initData }) => {
      window.Telegram = {
        WebApp: { initData, colorScheme: "dark", ready() {}, expand() {} },
      };
    },
    { initData },
  );
  await page.route("https://fonts.googleapis.com/**", (r) =>
    r.fulfill({ contentType: "text/css", body: "" }),
  );
  const payoutAttempts = [];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request(),
      url = new URL(request.url());
    const response = await route.fetch({
      url: `${api}${url.pathname}${url.search}`,
      headers: { ...request.headers(), origin: ui },
    });
    if (url.pathname === "/api/v1/payouts" && request.method() === "POST") {
      expect(response.ok()).toBeTruthy();
      payoutAttempts.push({
        key: request.headers()["idempotency-key"],
        result: await response.json(),
      });
      // The real API committed; only its first reply is lost at the browser boundary.
      if (payoutAttempts.length === 1)
        return route.fulfill({
          status: 503,
          json: { detail: "Локальная проверка: ответ после commit потерян" },
        });
    }
    return route.fulfill({ response });
  });
  await page.goto(`${ui}/partners.html`);
  await expect(
    page.getByRole("heading", { name: "Привет, Owner!", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Тестовый баланс", { exact: true }),
  ).toBeVisible();
  const cookies = await page.context().cookies(ui);
  expect(
    cookies.some((c) => c.name === "gramly_partners_session" && c.httpOnly),
  ).toBeTruthy();
  expect(
    cookies.some((c) => c.name === "gramly_partners_csrf" && !c.httpOnly),
  ).toBeTruthy();
  const beforeResponse = await page.request.get(`${api}/api/v1/dashboard`);
  expect(beforeResponse.ok()).toBeTruthy();
  const before = await beforeResponse.json();
  expect(cents(before.balance.available_usd)).toBeGreaterThanOrEqual(100n);

  const navigation = page.getByRole("navigation", { name: "Разделы кабинета" });
  await navigation
    .getByRole("button", { name: "Продажи", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "История продаж", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Тестовая продажа", { exact: false }).first(),
  ).toBeVisible();
  await navigation
    .getByRole("button", { name: "Выплаты", exact: true })
    .click();
  await page.getByLabel("Сумма, USD", { exact: true }).fill("1.00");
  await page
    .getByRole("button", { name: "Создать тестовую заявку", exact: true })
    .click();
  await expect(
    page.getByText("Локальная проверка: ответ после commit потерян", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(page.getByLabel("Сумма, USD", { exact: true })).toHaveValue(
    "1.00",
  );
  await page
    .getByRole("button", { name: "Создать тестовую заявку", exact: true })
    .click();
  await expect(page.getByLabel("Сумма, USD", { exact: true })).toHaveValue("");
  expect(payoutAttempts).toHaveLength(2);
  expect(payoutAttempts[0].key).toBe(payoutAttempts[1].key);
  expect(payoutAttempts[0].result.id).toBe(payoutAttempts[1].result.id);
  const afterResponse = await page.request.get(`${api}/api/v1/dashboard`);
  expect(afterResponse.ok()).toBeTruthy();
  const after = await afterResponse.json();
  expect(
    cents(before.balance.available_usd) - cents(after.balance.available_usd),
  ).toBe(100n);
  expect(
    cents(after.balance.reserved_usd) - cents(before.balance.reserved_usd),
  ).toBe(100n);
  expect(after.is_test).toBe(true);
});
