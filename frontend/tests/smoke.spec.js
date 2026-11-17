import { test, expect } from "@playwright/test";

test("Hello landing keeps configured launch links and links to privacy", async ({ page }) => {
  const errors = [], api = [], external = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/")) api.push(url.pathname);
    if (url.origin !== new URL(process.env.GRAMLY_TEST_URL || "http://127.0.0.1:8000").origin) external.push(url.origin);
  });
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Приветствия для");
  await expect(page.getByRole("link", { name: "Открыть Hello" })).toHaveCount(2);
  await expect(page.locator("#hello .g-button")).toHaveAttribute("href", /^https:\/\/t\.me\/[^?]+\?startapp=dashboard$/);
  await expect(page.getByRole("link", { name: /View/ })).toHaveCount(1);
  await expect(page.getByRole("link", { name: "Политика конфиденциальности" })).toHaveAttribute("href", "/privacy/");
  await expect(page).toHaveTitle("Gramly Hello — приветствия для Telegram");
  await expect(page.getByText(/Partners|партнёр/i)).toHaveCount(0);
  await expect(page.getByRole("link", { name: /CRM/i })).toHaveCount(0);
  await expect(page.locator(".g-mascot--hero.is-loaded svg")).toBeAttached();
  expect(errors).toEqual([]); expect(api).toEqual([]); expect(external).toEqual([]);
});

test("mascots advance, pause, respect preference changes and stop offscreen", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto("/");
  const art = page.locator(".g-mascot--hero .g-mascot__animation");
  await expect(art.locator("svg")).toBeAttached();
  const before = await art.innerHTML();
  await expect.poll(() => art.innerHTML()).not.toBe(before);
  const button = page.locator(".g-scene--hero [data-motion-toggle]");
  await button.click();
  await expect(button).toHaveAttribute("aria-pressed", "true");
  const paused = await art.innerHTML(); await page.waitForTimeout(180);
  expect(await art.innerHTML()).toBe(paused);
  await button.click();
  await expect.poll(() => art.innerHTML()).not.toBe(paused);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(button).toBeDisabled();
  const reduced = await art.innerHTML(); await page.waitForTimeout(180);
  expect(await art.innerHTML()).toBe(reduced);
  expect(await page.evaluate(() => getComputedStyle(document.documentElement).scrollBehavior)).toBe("auto");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await expect(button).toBeEnabled();
  await page.locator("#choose").scrollIntoViewIfNeeded();
  await page.waitForTimeout(100);
  const hidden = await art.innerHTML(); await page.waitForTimeout(180);
  expect(await art.innerHTML()).toBe(hidden);
});

test("all scene assets, typography and layout work at supported widths", async ({ page }, info) => {
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("response", response => { if (response.status() >= 400) errors.push(new URL(response.url()).pathname); });
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 1000 }); await page.goto("/");
    await page.evaluate(() => document.fonts.ready);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(await page.locator(".g-wordmark").evaluate(n => getComputedStyle(n).fontFamily)).toContain("Unbounded");
    expect(await page.locator("h1").evaluate(n => getComputedStyle(n).fontFamily)).toContain("IBM Plex Sans");
    expect(await page.locator(".g-masthead__index .g-mono").evaluate(n => getComputedStyle(n).fontFamily)).toContain("IBM Plex Mono");
    for (const selector of [".g-mascot--hero", ".g-mascot--hello"]) {
      const art = page.locator(selector); await art.scrollIntoViewIfNeeded();
      await expect(art.locator(".g-mascot__animation svg")).toBeAttached();
      const box = await art.boundingBox(); expect(Math.abs(box.width - box.height)).toBeLessThan(1);
    }
    await page.screenshot({ path: info.outputPath(`landing-${width}.png`), fullPage: true });
  }
  expect(errors).toEqual([]);
});

test("mobile anchors, Escape, FAQ and persisted navigation remain usable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce" }); await page.goto("/");
  const menu = page.locator("[data-nav-toggle]");
  await menu.click(); await page.keyboard.press("Escape"); await expect(menu).toBeFocused();
  await menu.click(); await page.getByRole("navigation").getByRole("link", { name: "Hello", exact: true }).click();
  await expect(menu).toHaveAttribute("aria-expanded", "false");
  await expect.poll(async () => {
    const header = await page.locator(".g-nav").boundingBox();
    const target = await page.locator("#hello").boundingBox();
    return target.y >= header.height && target.y < 150;
  }).toBe(true);
  const question = page.locator("summary").first(); await question.focus(); await page.keyboard.press("Enter");
  await expect(page.locator("details").first()).toHaveAttribute("open", "");
  await expect(page.locator("details").first().locator("p")).toBeVisible();
  await page.evaluate(() => dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
  await menu.click(); await expect(menu).toHaveAttribute("aria-expanded", "true");
});

test("content, product links and native FAQ work without JavaScript", async ({ browser }, info) => {
  const context = await browser.newContext({ javaScriptEnabled: false, reducedMotion: "reduce" }); const page = await context.newPage();
  await page.goto(process.env.GRAMLY_TEST_URL || "http://127.0.0.1:8000");
  await expect(page.locator("h1")).toContainText("Приветствия для");
  await expect(page.locator("[data-mascot-poster]")).toHaveCount(2);
  await expect(page.locator(".g-mascot--hero img")).toBeVisible();
  await page.locator("summary").first().click();
  await expect(page.locator("details").first().locator("p")).toBeVisible();
  await expect(page.locator("#choose a.g-button")).toHaveCount(1);
  await page.getByRole("link", { name: "Политика конфиденциальности" }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/privacy\/$/);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Политика конфиденциальности");
  await page.setViewportSize({ width: 320, height: 840 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("privacy-320.png"), fullPage: true });
  await page.getByRole("link", { name: "Gramly Hello", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Приветствия для");
  await context.close();
});

test("animation failure preserves the mascot fallback and functional page", async ({ page }) => {
  await page.route("**/crocosaurus-*.json", route => route.abort());
  await page.goto("/");
  await expect(page.locator(".g-mascot--hero img")).toBeVisible();
  await expect(page.locator("#hello .g-button")).toBeVisible();
  await page.locator("summary").first().click();
  await expect(page.locator("details").first().locator("p")).toBeVisible();
});
