import { test, expect } from "@playwright/test";
test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");

async function setup(page, { theme = "dark", conflict = false, retry = false } = {}) {
  const channels = [
    { id: 10, title: "Канал с длинным названием для новых подписчиков", can_invite_users: true, auto_approve: false, approval_delay_seconds: 3600, revision: 1, pending_requests: 12, scheduled_requests: 0 },
    { id: 11, title: "Уже запущенный канал", can_invite_users: true, auto_approve: true, approval_delay_seconds: 0, revision: 1, pending_requests: 0, scheduled_requests: 4 },
    { id: 12, title: "Без права приглашать", can_invite_users: false, auto_approve: false, approval_delay_seconds: 0, revision: 1, pending_requests: 0, scheduled_requests: 0 },
  ];
  const saves = [];
  await page.addInitScript(theme => {
    localStorage.setItem("gramly-hello-theme", theme);
    window.Telegram = { WebApp: { initData: "synthetic", ready() {}, expand() {} } };
  }, theme);
  await page.route("https://fonts.googleapis.com/**", r => r.fulfill({ contentType: "text/css", body: "" }));
  await page.route("https://telegram.org/**", r => r.fulfill({ contentType: "application/javascript", body: "" }));
  await page.route("**/api/v1/**", async route => {
    const req = route.request(), path = new URL(req.url()).pathname.replace("/api/v1", "");
    let json = {};
    if (path === "/session/telegram") json = { csrf_token: "test" };
    else if (path === "/me") json = { owner: { first_name: "Тест" }, access: { plan_name: "Free" } };
    else if (path === "/bots") json = { bots: [{ id: 8, username: "gramly_test", display_name: "Test", channels: 3, contacts: 100, approval_channels: channels.filter(c => c.auto_approve).length, channel_approval_enabled: true }] };
    else if (path === "/bots/8") json = { channels, channel_approval_enabled: true };
    else if (path.endsWith("/flows")) json = { flows: [] };
    else if (path === "/plans") json = { plans: [] };
    else if (req.method() === "PATCH") {
      const data = req.postDataJSON(); saves.push({ data, key: req.headers()["idempotency-key"] });
      if (conflict) return route.fulfill({ status: 409, json: { detail: "Настройки изменены в другом окне" } });
      if (retry && saves.length === 1) return route.fulfill({ status: 503, json: { detail: "Временная ошибка сети" } });
      const c = channels.find(c => c.id === Number(path.split("/")[2]));
      Object.assign(c, data, { revision: c.revision + 1 }); json = c;
    } else if (path.endsWith("/check-rights")) {
      channels[2].can_invite_users = true; json = { can_invite_users: true };
    }
    return route.fulfill({ json });
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html?section=bots&bot_id=8`);
  await page.getByRole("button", { name: "Приём заявок", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Приём заявок" })).toBeVisible();
  return saves;
}

test("enabling defaults to new requests, keeps a one-hour delay, and retries the same mutation", async ({ page }) => {
  const saves = await setup(page, { retry: true });
  await page.getByRole("switch", { name: /Принимать заявки автоматически: Канал/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("radio", { name: "Только новые", exact: true })).toBeChecked();
  await expect(dialog.getByText("Принятие не раньше чем через 1 ч.")).toBeVisible();
  await dialog.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Временная ошибка сети");
  await expect(dialog.getByRole("textbox")).toHaveValue("00:01:00:00");
  await dialog.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(dialog).not.toBeVisible();
  expect(saves[0]).toEqual(saves[1]);
  expect(saves[1].data).toMatchObject({ auto_approve: true, approval_delay_seconds: 3600, include_pending: false });
});

test("backlog choice, validation, conflict reload and permission check", async ({ page }) => {
  await setup(page, { conflict: true });
  await expect(page.getByRole("switch", { name: /Принимать заявки автоматически: Без права/ })).toBeDisabled();
  await page.getByRole("button", { name: "Проверить права" }).click();
  await expect(page.getByRole("switch", { name: /Принимать заявки автоматически: Без права/ })).toBeEnabled();
  await page.getByRole("switch", { name: /Принимать заявки автоматически: Канал/ }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("radio", { name: "Новые и накопленные" }).check();
  await dialog.getByRole("textbox").fill("181:00:00:00");
  await dialog.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("180 дней");
  await dialog.getByRole("button", { name: "30 секунд", exact: true }).click();
  await dialog.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("другом окне");
  await dialog.getByRole("button", { name: "Загрузить актуальные настройки" }).click();
  // Same revision in this fixture: reloading must reset the form too.
  await expect(dialog.getByRole("textbox")).toHaveValue("00:01:00:00");
});

for (const theme of ["dark", "light"]) for (const width of [390,430,1440]) {
  test(`@visual channel settings and mobile sheet fit ${theme} at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await setup(page, { theme });
    await expect(page.locator(".workspace-detail-strip").getByText("1 из 3 каналов",{exact:true})).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.getByRole("switch", { name: /Принимать заявки автоматически: Канал/ }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await page.getByRole("dialog").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.screenshot({ path: `output/playwright/channel-approval-${theme}-${width}.png` });
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).not.toBeVisible();
  });
}
