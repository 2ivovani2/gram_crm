import { test, expect } from "@playwright/test";

test("approved landing keeps both products and configured launch links", async ({ page }) => {
  const errors = [], api = [], external = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/")) api.push(url.pathname);
    if (url.origin !== new URL(process.env.GRAMLY_TEST_URL || "http://127.0.0.1:8000").origin) external.push(url.origin);
  });
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Приветствия.");
  await expect(page.locator(".g-product-index > a")).toHaveCount(2);
  await expect(page.getByRole("link", { name: "Открыть Partners" })).toHaveCount(2);
  await expect(page.getByRole("link", { name: "Открыть Hello" })).toHaveCount(2);
  await expect(page.locator("#partners .g-button")).toHaveAttribute("href", /^https:\/\/t\.me\/[^?]+\?start=from_landing$/);
  await expect(page.locator("#hello .g-button")).toHaveAttribute("href", /^https:\/\/t\.me\/[^?]+\?startapp=dashboard$/);
  await expect(page.getByRole("link", { name: /View/ })).toHaveCount(1);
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
    expect(await page.locator(".g-product-link__label").first().evaluate(n => getComputedStyle(n).fontFamily)).toContain("IBM Plex Mono");
    for (const selector of [".g-mascot--hero", ".g-mascot--gift", ".g-mascot--hello"]) {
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
  await menu.click(); await page.getByRole("navigation").getByRole("link", { name: "Partners", exact: true }).click();
  await expect(menu).toHaveAttribute("aria-expanded", "false");
  await expect.poll(async () => {
    const header = await page.locator(".g-nav").boundingBox();
    const target = await page.locator("#partners").boundingBox();
    return target.y >= header.height && target.y < 150;
  }).toBe(true);
  const question = page.locator("summary").first(); await question.focus(); await page.keyboard.press("Enter");
  await expect(page.locator("details").first()).toHaveAttribute("open", "");
  await expect(page.locator("details").first().locator("p")).toBeVisible();
  await page.evaluate(() => dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
  await menu.click(); await expect(menu).toHaveAttribute("aria-expanded", "true");
});

test("content, product links and native FAQ work without JavaScript", async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false }); const page = await context.newPage();
  await page.goto(process.env.GRAMLY_TEST_URL || "http://127.0.0.1:8000");
  await expect(page.locator("h1")).toContainText("Приветствия.");
  await expect(page.locator("[data-mascot-poster]")).toHaveCount(3);
  await expect(page.locator(".g-mascot--hero img")).toBeVisible();
  await page.locator("summary").first().click();
  await expect(page.locator("details").first().locator("p")).toBeVisible();
  await expect(page.locator("#choose a.g-button")).toHaveCount(2);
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
