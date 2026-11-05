import { test, expect } from "@playwright/test";

test.describe("Gramly public welcome experience", () => {
  test("landing explains the welcome product and has no CRM entry points", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });

    await expect(page.getByRole("heading", { level: 1 })).toContainText("Встречайте");
    await expect(page.getByRole("link", { name: /Настроить Hello/ })).toBeVisible();
    await expect(page.locator(".m-scene-card--hello")).toContainText("Мария");
    await expect(page.getByRole("heading", { name: "Business", exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: /CRM/i })).toHaveCount(0);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(1);
  });

  test("paid access starts with the existing USDT wallet entry", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const wallet = page.locator(".m-wallet-entry");
    await expect(wallet).toContainText("Минимальное пополнение — 3 USDT");
    await expect(wallet).toContainText("Выберите доступ");
    await expect(wallet).toContainText("Подтвердите списание");
    await expect(wallet).toContainText("Точную сумму списания в USDT");
    await expect(wallet.getByRole("link", { name: "Пополнить баланс", exact: true })).toHaveAttribute("href", /^https:\/\/t\.me\/[^?]+$|^#prices$/);
    await expect(page.locator(".m-price--business").getByRole("link", { name: "Пополнить баланс", exact: true })).toBeVisible();
    await expect(page.locator(".m-price--private").getByRole("link", { name: "Открыть баланс", exact: true })).toBeVisible();
    await expect(page.locator(".m-wallet-renewal")).toContainText("оплаченный срок доступа сохранится");
  });

  test("mobile navigation remains keyboard and touch accessible", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const toggle = page.getByRole("button", { name: "Открыть меню" });
    await toggle.click();
    await expect(page.getByRole("button", { name: "Закрыть меню" })).toHaveAttribute("aria-expanded", "true");
    await expect(page.getByLabel("Основная навигация").getByRole("link", { name: "Как работает" })).toBeVisible();
  });

  test("hero remains complete without JavaScript", async ({ browser }) => {
    const context = await browser.newContext({ javaScriptEnabled: false });
    const page = await context.newPage();
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Встречайте");
    await expect(page.locator(".m-mascot--hero").first()).toBeVisible();
    await expect(page.getByText("Аналитика канала — $0.")).toBeVisible();
    await context.close();
  });

  test("Cubigator stays static when motion preference changes", async ({ page }) => {
    const mascotRequests = [];
    const errors = [];
    page.on("request", request => { if (/cubigator|crocosaurus|lottie/i.test(request.url())) mascotRequests.push(request.url()); });
    page.on("pageerror", error => errors.push(error.message));
    page.on("requestfailed", request => { if (/cubigator|crocosaurus|lottie/i.test(request.url())) errors.push(request.url()); });
    page.on("response", response => { if (/cubigator|crocosaurus|lottie/i.test(response.url()) && response.status() >= 400) errors.push(response.url()); });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const posters = page.locator("[data-mascot-poster]");
    await expect(posters).toHaveCount(2);
    for (const poster of await posters.all()) {
      await expect(poster).toHaveAttribute("src", /brand\/cubigator-wave\.png$/);
      await expect(poster).toBeVisible();
      await expect.poll(() => poster.evaluate(image => image.complete && image.naturalWidth === 1254)).toBe(true);
    }
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.locator("#choose").scrollIntoViewIfNeeded();
    await expect(posters.last()).toBeVisible();
    await expect(page.locator("[data-mascot-animation]")).toHaveCount(0);
    expect(mascotRequests.length).toBeGreaterThan(0);
    expect(mascotRequests.every(url => /brand\/cubigator-wave\.png$/.test(url))).toBe(true);
    expect(errors).toEqual([]);
  });

  test("supported responsive widths have no horizontal overflow", async ({ page }) => {
    for (const viewport of [
      { width: 360, height: 800 },
      { width: 390, height: 844 },
      { width: 430, height: 932 },
      { width: 768, height: 1024 },
      { width: 1440, height: 900 },
    ]) {
      await page.setViewportSize(viewport);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await page.evaluate(() => document.fonts.ready);
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, `overflow at ${viewport.width}px`).toBeLessThanOrEqual(1);
    }
  });

  test("@visual captures supported responsive widths", async ({ page }, testInfo) => {
    for (const viewport of [
      { width: 360, height: 800 },
      { width: 390, height: 844 },
      { width: 430, height: 932 },
      { width: 1440, height: 900 },
    ]) {
      await page.setViewportSize(viewport);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await page.emulateMedia({ reducedMotion: "reduce" });
      const screenshot = await page.screenshot({ fullPage: true });
      await testInfo.attach(`landing-${viewport.width}`, { body: screenshot, contentType: "image/png" });
    }
  });
});


test("landing sample steps are keyboard accessible and never navigate away", async ({ page }) => {
  await page.goto("/");
  const example = page.locator("[data-hello-demo]");
  await example.getByRole("button", { name: "Полезное", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(example.locator(".m-message > p")).toContainText("собрали полезное");
  await expect(example.locator("[data-example-caption]")).toContainText("Через 15 минут");
  await expect(example.getByRole("button", { name: "Полезное", exact: true })).toHaveAttribute("aria-pressed", "true");
  await example.getByRole("button", { name: "На связи", exact: true }).click();
  await expect(example.locator(".m-message > p")).toContainText("Как вам первые материалы");
  expect(new URL(page.url()).pathname).toBe("/");
});

test("Cubigator keeps both reserved areas at mobile and desktop widths", async ({ page }, testInfo) => {
  test.setTimeout(60_000);
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({ path: testInfo.outputPath(`cubigator-hero-${width}.png`) });
    for (const selector of [".m-mascot--hero", ".m-mascot--final"]) {
      const art = page.locator(`${selector} [data-mascot-art]`);
      const image = art.locator("img");
      await image.scrollIntoViewIfNeeded();
      await expect(image).toBeVisible();
      const box = await art.boundingBox();
      const picture = await image.boundingBox();
      expect(Math.abs(box.width - box.height)).toBeLessThanOrEqual(1);
      expect(picture.width).toBeLessThanOrEqual(box.width + 1);
      expect(picture.height).toBeLessThanOrEqual(box.height + 1);
      expect(await image.evaluate(node => node.naturalWidth === node.naturalHeight && node.complete)).toBe(true);
    }
    await page.locator(".m-final__card").screenshot({ path: testInfo.outputPath(`cubigator-final-${width}.png`) });
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  }
});


test("@visual compare released and redesigned landing", async ({ page }, testInfo) => {
  test.skip(!process.env.GRAMLY_CAPTURE_BASELINE, "Explicit public baseline capture only");
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1080 });
    await page.goto("https://gramly.tech/", { waitUntil: "domcontentloaded" });
    await page.screenshot({ path: testInfo.outputPath(`before-${width}.png`), fullPage: true });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.screenshot({ path: testInfo.outputPath(`after-${width}.png`), fullPage: true });
    await page.screenshot({ path: testInfo.outputPath(`hero-${width}.png`) });
    await page.locator(".m-final__card").screenshot({ path: testInfo.outputPath(`final-${width}.png`) });
    await page.locator(".m-product-chapter--hello").screenshot({ path: testInfo.outputPath(`hello-${width}.png`) });
    await page.locator(".m-product-chapter--view").screenshot({ path: testInfo.outputPath(`view-${width}.png`) });
  }
});

test("landing motion and asset routes respect reduced motion", async ({ page }, info) => {
  const errors = [];
  page.on("pageerror", error => errors.push(error.name));
  page.on("response", response => {
    if (new URL(response.url()).origin === new URL(page.url()).origin && response.status() >= 400) errors.push(new URL(response.url()).pathname);
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto("/");
  await page.evaluate(() => document.fonts.ready);
  await expect.poll(() => page.locator(".m-hero-signal [data-beam-pulse]").getAttribute("d")).toMatch(/^M /);
  await expect.poll(() => page.locator(".m-hero-signal [data-beam-pulse]").evaluate(node => getComputedStyle(node).animationPlayState)).toBe("running");
  expect(await page.locator(".m-hero-signal [data-beam-pulse]").evaluate(node => getComputedStyle(node).animationIterationCount)).toBe("2");
  await expect.poll(() => page.locator('.m-scene-card--hello').evaluate(node => Math.abs(new DOMMatrix(getComputedStyle(node).transform).m42))).toBeLessThanOrEqual(.1);
  await expect.poll(() => page.locator('.m-brand-scene').evaluate(scene => {
    const path=scene.querySelector('[data-beam-pulse]'), box=scene.getBoundingClientRect();
    const target=scene.querySelector('[data-beam-to] > span').getBoundingClientRect();
    const end=path.getPointAtLength(path.getTotalLength());
    return Math.hypot(end.x-(target.left-box.left+target.width/2),end.y-(target.top-box.top+target.height/2));
  })).toBeLessThanOrEqual(1);
  const preview = page.locator("[data-partners-preview]");
  await preview.getByRole("tab", { name: "Мои боты", exact: true }).click();
  await expect(preview.getByRole("tabpanel")).toContainText("Не подключён");
  await page.emulateMedia({ reducedMotion: "reduce" });
  const selected = preview.getByRole("tab", { selected: true });
  const target = await selected.boundingBox();
  const indicator = await preview.locator("[data-demo-selection]").boundingBox();
  expect(Math.abs(target.x - indicator.x)).toBeLessThanOrEqual(1);
  expect(Math.abs(target.width - indicator.width)).toBeLessThanOrEqual(1);
  await expect.poll(() => preview.getByRole("tabpanel").evaluate(node => getComputedStyle(node).transform)).toBe("none");
  await page.locator(".m-hero").scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("landing-motion-static-1440.png") });
  expect(errors).toEqual([]);
});


test("persisted pagehide and browser Back keep Partners controls and mobile anchor usable", async ({ page }, info) => {
  await page.setViewportSize({ width:390, height:1000 });
  await page.emulateMedia({ reducedMotion:"reduce" });
  await page.goto("/");
  // Exercise the persisted lifecycle even on browsers that choose a full reload on Back.
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted:true })));
  await page.locator("[data-partners-preview]").getByRole("tab", { name:"Мои боты", exact:true }).click();
  await expect(page.locator("[data-partners-preview]").getByRole("tabpanel")).toContainText("Не подключён");
  await page.goto("/?preview-away=1");
  await page.goBack();
  await page.locator("[data-partners-preview]").getByRole("tab", { name:"Выплаты", exact:true }).click();
  await expect(page.locator("[data-partners-preview]").getByRole("tabpanel")).toContainText("Заявок пока нет");
  await page.getByRole("button", { name:"Открыть меню", exact:true }).click();
  await page.getByLabel("Основная навигация").getByRole("link", { name:"Partners", exact:true }).click();
  await expect(page.getByRole("button", { name:"Открыть меню", exact:true })).toHaveAttribute("aria-expanded","false");
  await expect.poll(async () => {
    const nav = await page.locator("[data-landing-nav]").boundingBox();
    const badge = await page.locator("#partners .m-chip").boundingBox();
    return badge.y >= nav.y + nav.height + 8 && badge.y < 350;
  }).toBe(true);
  await page.screenshot({ path:info.outputPath("partners-mobile-anchor-390.png") });
});
