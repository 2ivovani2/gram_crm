import { test, expect } from "@playwright/test";

test.describe("Gramly public welcome experience", () => {
  test("landing explains the welcome product and has no CRM entry points", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });

    await expect(page.getByRole("heading", { level: 1 })).toContainText("Ближе к людям");
    await expect(page.getByRole("link", { name: /Настроить Hello/ })).toBeVisible();
    await expect(page.locator(".m-message--hero")).toContainText("Мария");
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
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Ближе к людям");
    await expect(page.locator(".m-mascot")).toBeVisible();
    await expect(page.getByText("Аналитика канала — $0.")).toBeVisible();
    await context.close();
  });

  test("mascot stays static for reduced motion and an unavailable animation", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("[data-mascot-poster]")).toBeVisible();
    await expect(page.locator("[data-mascot-animation]")).toBeHidden();
    await page.route("**/brand/crocosaurus-wave.json", route => route.fulfill({ status: 404, body: "" }));
    await page.emulateMedia({ reducedMotion: "no-preference" });
    const failed = page.waitForResponse(response => response.url().endsWith("/brand/crocosaurus-wave.json"));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await failed;
    await expect(page.locator("[data-mascot-poster]")).toBeVisible();
    await expect(page.locator("[data-mascot-animation]")).toBeHidden();
  });

  test("supported responsive widths have no horizontal overflow", async ({ page }) => {
    for (const viewport of [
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
