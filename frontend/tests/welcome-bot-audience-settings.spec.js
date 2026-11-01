import { test, expect } from "@playwright/test";

test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");

async function setup(page, behavior = {}) {
  let enabled = false, text = "Подтвердите, что вы человек.", button = "✅ Я человек", revision = 0;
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
      channels: 1, contacts: 2, audience_captcha_enabled: enabled, audience_captcha_text: text,
      audience_captcha_button_text: button, audience_captcha_revision: revision };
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
      if (behavior.conflict) return route.fulfill({status:409,json:{detail:"Настройка уже изменилась"}});
      const change = route.request().postDataJSON();
      enabled = change.enabled; text = change.text ?? text; button = change.button_text ?? button; revision += 1;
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
  expect(writes[0].body).toEqual({ enabled: true, revision: 0 });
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


test("owner edits captcha text and button with preview and one saved revision", async ({ page }) => {
  const { writes } = await setup(page);
  await page.getByLabel("Текст капчи", {exact:true}).fill("Подтвердите, что вам есть 18 лет <не HTML>");
  await page.getByLabel("Текст кнопки подтверждения", {exact:true}).fill("Мне есть 18 лет");
  await expect(page.getByLabel("Предпросмотр капчи")).toContainText("<не HTML>");
  await expect(page.getByLabel("Предпросмотр капчи")).toContainText("Мне есть 18 лет");
  await page.getByRole("button", {name:"Сохранить капчу",exact:true}).click();
  await expect(page.getByText("Настройка сохранена.", {exact:true})).toBeVisible();
  expect(writes).toHaveLength(1);
  expect(writes[0].body).toEqual({enabled:false,text:"Подтвердите, что вам есть 18 лет <не HTML>",
    button_text:"Мне есть 18 лет",revision:0});
  await expect(page.getByRole("button", {name:"Сохранить капчу",exact:true})).toBeDisabled();
});

test("dirty captcha settings guard navigation and preserve edits on cancelled exit", async ({ page }) => {
  await setup(page);
  await page.getByLabel("Текст капчи", {exact:true}).fill("Мой новый текст");
  await page.getByRole("button", {name:"Приём заявок",exact:true}).click();
  await expect(page.getByRole("dialog", {name:"Несохранённые изменения"})).toBeVisible();
  await page.getByRole("button", {name:"Продолжить редактирование",exact:true}).click();
  await expect(page.getByLabel("Текст капчи", {exact:true})).toHaveValue("Мой новый текст");
});

test("stale save keeps the owner's draft and requires explicit reload", async ({ page }) => {
  await setup(page, {conflict:true});
  await page.getByLabel("Текст капчи", {exact:true}).fill("Мой черновик");
  await page.getByRole("button", {name:"Сохранить капчу",exact:true}).click();
  await expect(page.getByRole("alert")).toContainText("Настройка уже изменилась");
  await expect(page.getByLabel("Текст капчи", {exact:true})).toHaveValue("Мой черновик");
  await expect(page.getByRole("button", {name:"Загрузить текущую настройку",exact:true})).toBeVisible();
});
