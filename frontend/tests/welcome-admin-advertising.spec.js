import { test, expect } from "@playwright/test";
import { addEmoji, png } from "./welcome-editor-fixtures";
test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");

for (const width of [390, 430, 1440]) test(`advertising editor, single choice, toggle and conflict ${width}`, async ({ page }) => {
  await page.setViewportSize({ width, height: 932 });
  let state = { enabled: false, creative_id: null, revision: 0 }, items = [], failLoad = true, failEdit = false, failState = false;
  let stateGate = null;
  const stats = { sent: 20, scheduled: 1, processing: 1, retry: 1, failed: 2, cancelled: 3,
    clicks: 6, clicked_deliveries: 4, ctr: .2, last_sent_at: null, buttons: [] };
  await page.route("https://fonts.googleapis.com/**", route => route.fulfill({ contentType: "text/css", body: "" }));
  await page.route("**/api/admin/v1/**", async route => {
    const path = new URL(route.request().url()).pathname.replace("/api/admin/v1", "");
    if (path === "/advertising/state") {
      if (failState) return route.fulfill({ status: 503, json: { detail: "Не удалось сохранить переключатель" } });
      if (stateGate) await stateGate;
      const payload = route.request().postDataJSON();
      expect(payload.expected_revision).toBe(state.revision);
      state = { enabled: payload.enabled, creative_id: payload.creative_id, revision: state.revision + 1 };
      return route.fulfill({ json: state });
    }
    if (path === "/advertising" && route.request().method() === "GET") {
      if (failLoad) { return route.fulfill({ status: 503, json: { detail: "Статистика недоступна" } }); }
      return route.fulfill({ json: { state, creatives: items } });
    }
    if (path === "/advertising" && route.request().method() === "POST") {
      const payload = route.request().postDataJSON();
      expect(payload.spec.delay_after_seconds).toBe(items.length === 0 ? 90 : 0);
      expect(payload.spec.attachments).toHaveLength(items.length === 0 ? 3 : 1);
      expect(payload.spec.payload.entities.some(e => e.custom_emoji_id === "123456789")).toBe(true);
      expect(payload.spec.keyboard.rows[0]).toHaveLength(2);
      expect(payload.spec.localId).toBeUndefined();
      const saved = { ...payload, id: items.length + 1, revision: 1, stats };
      items.push(saved); return route.fulfill({ json: saved });
    }
    if (path === "/advertising/1") {
      if (failEdit) return route.fulfill({ status: 409, json: { detail: "Сообщение изменено другим администратором" } });
      const payload = route.request().postDataJSON();
      items[0] = { ...items[0], ...payload, revision: items[0].revision + 1 };
      return route.fulfill({ json: items[0] });
    }
    if (path === "/catalog-media") return route.fulfill({ json: { media_type: "photo", storage_key: `catalog/uploads/${"a".repeat(64)}.png`, original_name: "photo.png", mime_type: "image/png", size: 70, payload: {} } });
    if (path.startsWith("/catalog-media/") || path.startsWith("/editor/emoji/")) return route.fulfill({ contentType: "image/png", body: png });
    if (path === "/editor/emoji-sets") return route.fulfill({ json: { name: "Test", title: "Тестовый набор", items: [{ id: "123456789", emoji: "⭐", format: "webp" }] } });
    return route.fulfill({ json: null });
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);
  await page.getByRole("navigation", { name: "Разделы администрирования" }).getByRole("button", { name: "Реклама", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Статистика недоступна");
  await expect(page.getByText("Сообщений пока нет.", { exact: false })).toHaveCount(0);
  failLoad = false;
  await page.getByRole("button", { name: "Повторить загрузку" }).click();
  await expect(page.getByText("Сообщений пока нет.", { exact: false })).toBeVisible();
  await expect(page.getByText("Когда отправить первое сообщение", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Новое сообщение", exact: true }).click();
  await expect(page.getByLabel("Внутреннее название")).toBeFocused();
  await page.getByLabel("Внутреннее название").fill("Общее сообщение");
  await page.getByLabel("Минуты", { exact: true }).fill("1");
  await page.getByLabel("Секунды", { exact: true }).fill("30");
  await expect(page.locator(".ad-preview .timeline-delay")).toContainText("после успешного приветствия");
  await page.getByRole("textbox", { name: "Текст сообщения" }).fill("Привет после цепочки!");
  await addEmoji(page);
  await page.getByRole("button", { name: "Добавить ряд кнопок" }).click();
  await page.getByLabel("Название кнопки").fill("Сайт");
  await page.getByLabel("Ссылка", { exact: true }).fill("https://gramly.tech");
  await page.getByRole("button", { name: "Добавить рядом" }).click();
  await page.getByLabel("Название кнопки").nth(1).fill("Вторая");
  await page.getByLabel("Ссылка", { exact: true }).nth(1).fill("https://gramly.tech/second");
  const mediaInput = page.getByLabel("Добавить файлы", { exact: true });
  await mediaInput.setInputFiles([1, 2, 3, 4].map(i => ({ name: `photo${i}.png`, mimeType: "image/png", buffer: png })));
  await expect(page.getByRole("alert")).toContainText("осталось мест для 3 файлов");
  await expect(page.locator(".media-item")).toHaveCount(0);
  await mediaInput.setInputFiles([1, 2, 3].map(i => ({ name: `photo${i}.png`, mimeType: "image/png", buffer: png })));
  await expect(page.locator(".media-item")).toHaveCount(3);
  await expect(page.getByText("Максимум три файла, до 20 МБ каждый.", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Раньше", exact: true }).nth(1).click();
  await page.screenshot({ path: `/private/tmp/gramly-advertising-three-media-${width}.png`, fullPage: true });
  await page.getByRole("button", { name: "Сохранить сообщение", exact: true }).click();
  await expect(page.locator(".ad-metrics .studio-metric").filter({ has: page.getByText("Отправлено", { exact: true }) })).toContainText("20");
  await expect(page.getByLabel("Внутреннее название")).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "Отправлять рекламу после приветствий" })).toBeDisabled();
  let finishStateSave;
  stateGate = new Promise(resolve => { finishStateSave = resolve; });
  await page.getByRole("radio", { name: "Общее сообщение", exact: true }).check();
  await expect(page.getByRole("combobox", { name: "Период статистики" })).toBeDisabled();
  finishStateSave(); stateGate = null;
  await page.getByRole("switch", { name: "Отправлять рекламу после приветствий" }).click();
  await expect(page.getByRole("switch", { name: "Отправлять рекламу после приветствий" })).toBeChecked();
  // Create a second saved message; creation must not select or activate it.
  await page.getByRole("button", { name: "Новое сообщение", exact: true }).click();
  await page.getByLabel("Внутреннее название").fill("Второе сообщение");
  await page.getByRole("textbox", { name: "Текст сообщения" }).fill("Второе!");
  await addEmoji(page);
  await page.getByRole("button", { name: "Добавить ряд кнопок" }).click();
  await page.getByLabel("Название кнопки").fill("Один");
  await page.getByLabel("Ссылка", { exact: true }).fill("https://gramly.tech/one");
  await page.getByRole("button", { name: "Добавить рядом" }).click();
  await page.getByLabel("Название кнопки").nth(1).fill("Два");
  await page.getByLabel("Ссылка", { exact: true }).nth(1).fill("https://gramly.tech/two");
  await page.getByLabel("Добавить файлы", { exact: true }).setInputFiles({ name: "photo.png", mimeType: "image/png", buffer: png });
  await page.getByRole("button", { name: "Сохранить сообщение", exact: true }).click();
  await expect(page.getByRole("radio", { name: "Общее сообщение", exact: true })).toBeChecked();
  await page.getByRole("radio", { name: "Второе сообщение", exact: true }).check();
  await expect(page.getByRole("radio", { name: "Общее сообщение", exact: true })).not.toBeChecked();
  await page.getByRole("switch", { name: "Отправлять рекламу после приветствий" }).click();
  await expect(page.getByRole("switch", { name: "Отправлять рекламу после приветствий" })).not.toBeChecked();
  failState = true;
  await page.getByRole("switch", { name: "Отправлять рекламу после приветствий" }).click();
  await expect(page.getByRole("alert")).toContainText("Не удалось сохранить переключатель");
  await expect(page.getByRole("switch", { name: "Отправлять рекламу после приветствий" })).not.toBeChecked();
  failState = false;
  await page.getByRole("combobox", { name: "Период статистики" }).focus();
  await page.keyboard.press("Space");
  await page.keyboard.press("Escape");
  await page.getByRole("combobox", { name: "Период статистики" }).selectOption("7");
  await expect(page.getByRole("radio", { name: "Второе сообщение", exact: true })).toBeChecked();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: `/private/tmp/gramly-advertising-library-${width}.png`, fullPage: true });
  await page.getByRole("button", { name: "Редактировать Общее сообщение", exact: true }).click();
  await expect(page.locator(".ad-preview .timeline-delay")).toContainText("после успешного приветствия");
  await expect(page.getByLabel("Минуты", { exact: true })).toHaveValue("1");
  await expect(page.getByLabel("Секунды", { exact: true })).toHaveValue("30");
  await expect(page.getByRole("textbox", { name: "Текст сообщения" })).toContainText("Привет после цепочки!");
  await page.getByLabel("Внутреннее название").fill("Локальные изменения");
  failEdit = true;
  await page.getByRole("button", { name: "Сохранить сообщение", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Сообщение изменено");
  await expect(page.getByLabel("Внутреннее название")).toHaveValue("Локальные изменения");
  await page.getByRole("button", { name: "К сообщениям", exact: true }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByLabel("Внутреннее название")).toHaveValue("Локальные изменения");
  await page.getByRole("navigation", { name: "Разделы администрирования" }).getByRole("button", { name: "Обзор продукта", exact: true }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: `/private/tmp/gramly-advertising-${width}.png`, fullPage: true });
});
