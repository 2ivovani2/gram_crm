import { test, expect } from "@playwright/test";

test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");

async function setup(page, behavior = {}) {
  let enabled = false;
  const writes = [];
  await page.route("https://fonts.googleapis.com/**", route => route.fulfill({ body: "", contentType: "text/css" }));
  await page.route("https://telegram.org/**", route => route.fulfill({ body: "", contentType: "application/javascript" }));
  await page.addInitScript(() => {
    window.Telegram = { WebApp: { initData: "synthetic-settings-test", ready() {}, expand() {} } };
  });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname.replace("/api/v1", "");
    let body = {};
    const bot = { id: 8, username: "test_bot", display_name: "Test", webhook_configured: true,
      channels: 1, contacts: 2, audience_captcha_enabled: enabled };
    if (path === "/session/telegram") body = { csrf_token: "test" };
    else if (path === "/me") body = { owner: { first_name: "Test" }, access: { plan_name: "Business" } };
    else if (path === "/bots") body = { bots: [bot] };
    else if (path === "/bots/8") {
      if (behavior.failRead) return route.fulfill({ status: 503, json: { detail: "Настройка временно недоступна" } });
      body = { bot, channels: [], channel_approval_enabled: true };
    } else if (path === "/bots/8/audience-captcha") {
      expect(route.request().method()).toBe("PATCH");
      writes.push({ body: route.request().postDataJSON(), key: route.request().headers()["idempotency-key"] });
      if (behavior.wait) await behavior.wait;
      if (behavior.failSave) return route.fulfill({ status: 503, json: { detail: "Не удалось сохранить настройку" } });
      enabled = route.request().postDataJSON().enabled;
      body = { bot_id: 8, audience_captcha_enabled: enabled };
      if (behavior.ownerChanged) enabled = false;
    } else if (path === "/plans") body = { plans: [] };
    else if (path.endsWith("/flows")) body = { flows: [] };
    await route.fulfill({ json: body });
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html?section=bots&bot_id=8`);
  await page.getByText("Дополнительные настройки", { exact: true }).click();
  const control = page.getByLabel("Капча при добавлении в базу", { exact: true });
  if (!behavior.failRead) await expect(control).toBeEnabled();
  return { control, writes };
}

test("bot captcha setting saves through a native keyboard control and waits for confirmation", async ({ page }) => {
  let release;
  const behavior = { wait: new Promise(resolve => { release = resolve; }) };
  const { control, writes } = await setup(page, behavior);
  await control.focus();
  await page.keyboard.press("Space");
  await expect(control).toBeDisabled();
  await expect(control).not.toBeChecked();
  await expect(page.getByRole("status").filter({ hasText: "Сохраняем" })).toBeVisible();
  release();
  await expect(control).toBeChecked();
  await expect(control).toBeEnabled();
  await expect(page.getByText("Настройка сохранена.", { exact: true })).toBeVisible();
  expect(writes).toHaveLength(1);
  expect(writes[0].body).toEqual({ enabled: true });
});

test("failed save keeps the value and retries with the same idempotency key", async ({ page }) => {
  const behavior = { failSave: true };
  const { control, writes } = await setup(page, behavior);
  await control.click();
  await expect(page.getByRole("alert")).toContainText("Не удалось сохранить настройку");
  await expect(control).not.toBeChecked();
  behavior.failSave = false;
  await page.getByRole("button", { name: "Повторить", exact: true }).click();
  await expect(control).toBeChecked();
  expect(writes).toHaveLength(2);
  expect(writes[0].key).toBe(writes[1].key);
});

test("current server state wins over a replayed mutation response", async ({ page }) => {
  const { control } = await setup(page, { ownerChanged: true });
  await control.click();
  await expect(page.getByText("Настройка сохранена.", { exact: true })).toBeVisible();
  await expect(control).not.toBeChecked();
});

test("unavailable setting is distinct from disabled and retry works at a narrow viewport", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const behavior = { failRead: true };
  await setup(page, behavior);
  await expect(page.getByRole("alert")).toContainText("Настройка временно недоступна");
  behavior.failRead = false;
  await page.getByRole("button", { name: "Повторить", exact: true }).click();
  await expect(page.getByLabel("Капча при добавлении в базу", { exact: true })).toBeEnabled();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});
