import { test, expect } from "@playwright/test";

test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");
for (const width of [390, 1440]) {
  test(`channel connection opens exact bot selection at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.route("https://fonts.googleapis.com/**", route => route.fulfill({ body: "", contentType: "text/css" }));
    await page.route("https://telegram.org/**", route => route.fulfill({ body: "", contentType: "application/javascript" }));
    await page.addInitScript(() => {
      window.connectionLinks = [];
      window.connectionCloses = 0;
      window.Telegram = { WebApp: { initData: "synthetic", ready() {}, expand() {},
        openTelegramLink(url) { window.connectionLinks.push(url); }, close() { window.connectionCloses += 1; } } };
    });
    const writes = [];
    await page.route("**/api/v1/**", async route => {
      const path = new URL(route.request().url()).pathname.replace("/api/v1", "");
      if (route.request().method() !== "GET") writes.push(path);
      let body = {};
      if (path === "/public-config") body = { interface_bot_username: "gramly_test" };
      if (path === "/session/telegram") body = { csrf_token: "test" };
      if (path === "/me") body = { owner: { first_name: "Test" }, access: { plan_name: "Business" } };
      if (path === "/bots") body = { bots: [{ id: 8, username: "selected_bot", display_name: "Selected",
        channels: 3, contacts: 10, webhook_configured: true }] };
      if (path === "/plans") body = { plans: [] };
      if (path.endsWith("/flows")) body = { flows: [] };
      await route.fulfill({ json: body });
    });
    await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html?section=bots&bot_id=8`);
    const button = page.getByRole("button", { name: "Подключить канал", exact: true });
    await expect(button).toBeVisible();
    await button.focus();
    await page.keyboard.press("Enter");
    await expect.poll(() => page.evaluate(() => window.connectionLinks)).toEqual(["https://t.me/gramly_test?start=connect_8"]);
    expect(await page.evaluate(() => window.connectionCloses)).toBe(1);
    await page.getByRole("button", { name: "Добавить бота", exact: true }).click();
    expect(await page.evaluate(() => window.connectionLinks)).toEqual([
      "https://t.me/gramly_test?start=connect_8", "https://t.me/gramly_test?start=add_bot",
    ]);
    expect(await page.evaluate(() => window.connectionCloses)).toBe(2);
    expect(writes.filter(path => path !== "/session/telegram")).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}
