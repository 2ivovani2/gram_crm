import {test,expect} from "@playwright/test";
import {origin,mediaId,bot,dashboard,pageOf,setup,go} from "./partners-fixtures.js";
test.skip(!origin,"Local Welcome Vite server required");
for (const width of [390, 1440])
  test(`Mini App excludes administration despite stale staff claims ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 932 });
    const adminRequests = [];
    page.on("request", request => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith("/api/v1/team/") || path.startsWith("/api/admin/"))
        adminRequests.push(path);
    });
    await setup(page, { session: {
      owner_allowed: width === 390,
      permissions: ["content.view", "access.manage", "payouts.manage"],
      is_super_admin: true,
    } });
    await go(page, "FAQ");
    await expect(page.getByRole("button", { name: /Команда|Комплекты|Сотрудники/ })).toHaveCount(0);
    await expect(page.getByRole("navigation", { name: "Разделы GramlyPartners" })).toHaveCount(0);
    expect(adminRequests).toEqual([]);
  });

for (const width of [390, 430, 1440])
  for (const theme of ["dark", "light"])
    test(`Partners responsive ${width} ${theme}`, async ({
      page,
    }, testInfo) => {
      await page.setViewportSize({ width, height: 932 });
      await setup(page, { theme });
      await expect(
        page.getByText("Тестовый баланс", { exact: true }),
      ).toBeVisible();
      await expect(page.getByRole("status", { name: "Актуальность статистики" })).toHaveCount(0);
      await page.getByRole("button", { name: "Изменить период и бота", exact: true }).click();
      await expect(page.getByLabel("С даты", { exact: true })).toHaveValue(
        "2026-11-01",
      );
      await expect(page.getByLabel("По дату", { exact: true })).toHaveValue(
        "2026-11-30",
      );
      await page.getByRole("button", { name: "Отмена", exact: true }).click();
      await expect(page.getByRole("dialog")).not.toBeVisible();
      const contrast = await page
        .locator(".partners-balance > strong")
        .first()
        .evaluate((node) => {
          const context = document.createElement("canvas").getContext("2d");
          const rgb = (value) => {
            context.fillStyle = value;
            context.fillRect(0, 0, 1, 1);
            return Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
          };
          const luminance = (values) =>
            values
              .map((value) => {
                const v = value / 255;
                return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
              })
              .reduce(
                (sum, value, index) =>
                  sum + value * [0.2126, 0.7152, 0.0722][index],
                0,
              );
          const text = luminance(rgb(getComputedStyle(node).color));
          const background = luminance(
            rgb(
              getComputedStyle(node.closest('[data-slot="card"]'))
                .backgroundColor,
            ),
          );
          return (
            (Math.max(text, background) + 0.05) /
            (Math.min(text, background) + 0.05)
          );
        });
      expect(contrast).toBeGreaterThanOrEqual(4.5);
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBeTruthy();
      await page.screenshot({
        path: testInfo.outputPath("dashboard.png"),
        fullPage: true,
      });
      await go(page, "Статистика");
      await page.getByRole("button", { name: "Доход", exact: true }).click();
      await expect(
        page.getByRole("img", { name: /Доход владельца/ }),
      ).toBeVisible();
      await page.getByText("Точные значения графика", { exact: true }).click();
      await expect(page.getByRole("table")).toBeVisible();
      await go(page, "Мои боты");
      await expect(
        page.getByRole("heading", { name: bot.title }),
      ).toBeVisible();
      await page.getByRole("button", { name: "Пауза", exact: true }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog")).not.toBeVisible();
      await go(page, "Продажи");
      await expect(
        page.getByText("Тестовая продажа", { exact: false }),
      ).toBeVisible();
      await go(page, "FAQ");
      await page.getByText("Как подключить бота?", { exact: true }).click();
      await expect(page.getByText(/<script>Это обычный текст/)).toBeVisible();
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBeTruthy();
    });

for (const stale of [true, false])
  test(`owner separates fresh balance from statistics freshness ${stale}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 932 });
    await setup(page, { theme: "light", session: { ledger_mode: "live" }, routeOverride: async (r, path) => {
      if (path !== "/dashboard") return false;
      await r.fulfill({ json: { ...dashboard, is_test: false, stale, collected_at: "2026-11-04T09:00:00Z",
        totals: { ...dashboard.totals, stars_equivalent_usd: "0.00" },
        balance: { available_usd: "17.25", reserved_usd: "0.00", stars_equivalent_usd: "0.00" } } });
      return true;
    } });
    const notice = page.getByRole("status", { name: "Актуальность статистики" });
    const balance = page.locator(".partners-balance");
    await expect(balance.getByRole("heading", { name: "Доступный баланс", exact: true })).toBeVisible();
    await expect(balance.locator("strong")).toContainText("17,25");
    await expect(balance).not.toContainText("устарела");
    await expect(page.getByRole("main")).not.toContainText("Stars");
    await expect(notice).toHaveCount(stale ? 1 : 0);
    if (stale) {
      await expect(notice).toContainText("Статистика устарела");
      await expect(notice.locator("time")).toHaveAttribute("datetime", "2026-11-04T09:00:00Z");
      await expect(notice).toContainText("12:00");
      await expect(notice).toContainText("Москва");
      await expect(balance).toContainText("Баланс рассчитан при загрузке.");
    }
    await go(page, "Статистика");
    await expect(notice).toHaveCount(stale ? 1 : 0);
    await expect(page.locator(".partners-balance")).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });

test("compact filters preserve selection on cancel and apply the whole query explicitly", async ({ page }) => {
  const queries = [];
  await setup(page, { routeOverride: async (r, path) => {
    if (path === "/dashboard") queries.push(Object.fromEntries(new URL(r.request().url()).searchParams));
    return false;
  } });
  await expect.poll(() => queries.at(-1)?.date_from).toBe("2026-11-01");
  const trigger = page.getByRole("button", { name: "Изменить период и бота", exact: true });
  const before = queries.length;
  await trigger.click();
  await page.getByLabel("С даты", { exact: true }).fill("2026-11-05");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).not.toBeVisible();
  await expect(trigger).toBeFocused();
  expect(queries).toHaveLength(before);
  await trigger.click();
  await expect(page.getByLabel("С даты", { exact: true })).toHaveValue("2026-11-01");
  await page.getByLabel("С даты", { exact: true }).fill("2026-11-05");
  await page.getByRole("combobox", { name: "Бот", exact: true }).selectOption("7");
  await page.getByRole("combobox", { name: "Группировка", exact: true }).selectOption("week");
  expect(queries).toHaveLength(before);
  await page.getByRole("button", { name: "Применить", exact: true }).click();
  await expect.poll(() => queries.at(-1)).toMatchObject({ bot_id: "7", date_from: "2026-11-05", date_to: "2026-11-30", group: "week" });
  await expect(trigger).toContainText("5 нояб.");
  await expect(trigger).toContainText(bot.title);
  await expect(trigger).toBeFocused();
});

test("conversion with no measurements keeps its table without drawing zero points", async ({ page }) => {
  await setup(page, { routeOverride: async (r, path) => {
    if (path !== "/dashboard") return false;
    await r.fulfill({ json: { ...dashboard, series: dashboard.series.map(p => ({ ...p, conversion_percent: null })) } });
    return true;
  } });
  await page.getByRole("button", { name: "Конверсия", exact: true }).click();
  await expect(page.getByText("Нет данных о конверсии за выбранный период.", { exact: true })).toBeVisible();
  await expect(page.locator(".partners-line-chart")).toHaveCount(0);
  await page.getByText("Точные значения графика", { exact: true }).click();
  await expect(page.getByRole("cell", { name: "Нет данных", exact: true })).toHaveCount(2);
  await page.locator(".partners-chart").getByRole("button", { name: "Продажи", exact: true }).click();
  await expect(page.locator(".partners-line-chart circle")).toHaveCount(2);
});

test("conversion gaps split the line and preserve measured zero", async ({ page }) => {
  const conversions = [null, "0.00", null, "50.00", "25.00"];
  await setup(page, { routeOverride: async (r, path) => {
    if (path !== "/dashboard") return false;
    await r.fulfill({ json: { ...dashboard, series: conversions.map((conversion_percent, i) => ({
      ...dashboard.series[0], date: `2026-11-0${i + 1}`, conversion_percent,
    })) } });
    return true;
  } });
  await page.getByRole("button", { name: "Конверсия", exact: true }).click();
  const svg = page.locator(".partners-line-chart");
  await expect(svg).toHaveAttribute("aria-label", /Конверсия, 3 точек/);
  await expect(svg.locator("circle")).toHaveCount(3);
  await expect(svg.locator("circle").first()).toHaveAttribute("cy", "180");
  expect((await svg.locator(".series").getAttribute("d")).match(/[ML]/g)).toEqual(["M", "M", "L"]);
  await page.getByText("Точные значения графика", { exact: true }).click();
  expect(await page.locator(".partners-chart-values tbody tr td:last-child").allTextContents()).toEqual([
    "Нет данных", "0.00%", "Нет данных", "50.00%", "25.00%",
  ]);
});

test("owner can cancel a connecting bot without enabling pause or switch", async ({ page }) => {
  let status = "connecting", submitted;
  await setup(page, { routeOverride: async (r, path) => {
    if (path === "/bots") {
      await r.fulfill({ json: { items: [{ ...bot, status }] } });
      return true;
    }
    if (path === `/bots/${bot.id}/actions`) {
      submitted = r.request().postDataJSON();
      status = "detaching";
      await r.fulfill({ json: { ...bot, status, revision: 3 } });
      return true;
    }
    return false;
  } });
  await go(page, "Мои боты");
  await expect(page.getByText("Подключается", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Пауза", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Сменить ПП", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Отключить", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Подтвердить", exact: true }).click();
  await expect(page.getByText("Отключается", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Отключить", exact: true })).toHaveCount(0);
  expect(submitted).toEqual({ action: "detach", revision: bot.revision });
});

test("payout retry preserves idempotency key and own CSRF", async ({
  page,
}) => {
  const attempts = [];
  await setup(page, {
    routeOverride: async (r, path) => {
      if (path !== "/payouts" || r.request().method() !== "POST") return false;
      attempts.push({
        headers: await r.request().allHeaders(),
        body: r.request().postData(),
      });
      await r.fulfill(
        attempts.length === 1
          ? { status: 503, json: { detail: "Временно недоступно" } }
          : {
              json: {
                id: 2,
                amount_usd: "10.00",
                status: "requested",
                is_test: true,
              },
            },
      );
      return true;
    },
  });
  await go(page, "Выплаты");
  await page.getByLabel("Сумма, USD", { exact: true }).fill("10.00");
  await page
    .getByRole("button", { name: "Создать тестовую заявку", exact: true })
    .click();
  await expect(
    page.getByText("Временно недоступно", { exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Сумма, USD", { exact: true })).toHaveValue(
    "10.00",
  );
  await page
    .getByRole("button", { name: "Создать тестовую заявку", exact: true })
    .click();
  await expect(page.getByLabel("Сумма, USD", { exact: true })).toHaveValue("");
  expect(attempts).toHaveLength(2);
  expect(attempts[0].headers["idempotency-key"]).toBe(
    attempts[1].headers["idempotency-key"],
  );
  expect(attempts[0].headers["x-csrf-token"]).toBe("partners-csrf");
  expect(attempts[0].body).toBe(attempts[1].body);
});

test("failed dashboard is an error with retry, not an empty zero", async ({
  page,
}) => {
  let failed = true;
  await setup(page, {
    routeOverride: async (r, path) => {
      if (path !== "/dashboard" || !failed) return false;
      await r.fulfill({
        status: 503,
        json: { detail: "Статистика временно недоступна" },
      });
      return true;
    },
  });
  await expect(page.getByRole("alert")).toContainText(
    "Статистика временно недоступна",
  );
  await expect(
    page.getByText("Тестовый баланс", { exact: true }),
  ).not.toBeVisible();
  failed = false;
  await page
    .getByRole("button", { name: "Повторить загрузку", exact: true })
    .click();
  await expect(
    page.getByText("Тестовый баланс", { exact: true }),
  ).toBeVisible();
});

for (const failure of ["load", "render"])
  test(`Partners ${failure} failure preserves Hello admin navigation`, async ({ page }) => {
    await page.route("**/api/admin/v1/**", r => r.fulfill({ json: null }));
    await page.route(/\/(?:src\/admin-partners\.tsx(?:\?.*)?|assets\/admin-partners-[^/]+\.js)$/, r =>
      failure === "load"
        ? r.abort("failed")
        : r.fulfill({ contentType: "text/javascript", body: 'export default function BrokenPartners(){throw new Error("test render failure")}' }),
    );
    await page.goto(`${origin}/admin.html`);
    const navigation = page.getByRole("navigation", { name: "Разделы администрирования" });
    await navigation.getByRole("button", { name: /^Кружочки/ }).click();
    await expect(page.getByRole("heading", { name: "Раздел «Кружочки» не загрузился", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Обновить страницу", exact: true })).toBeVisible();
    await expect(navigation).toBeVisible();
    await navigation.getByRole("button", { name: /^Обзор продукта/ }).click();
    await expect(page.getByRole("heading", { name: "Обзор продуктов", exact: true })).toBeVisible();
    await expect(page.getByText("Показатели пока недоступны.", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Раздел «Кружочки» не загрузился", exact: true })).not.toBeVisible();
    await navigation.getByRole("button", { name: /^Видеообучение/ }).click();
    await expect(page.getByRole("heading", { name: "Видеообучение", exact: true })).toBeVisible();
  });

test("Partners admin lazy-loads separately and catalog preserves title on upload failure", async ({
  page,
}) => {
  await page.route("**/api/admin/v1/**", async (r) => {
    const path = new URL(r.request().url()).pathname.replace(
      "/api/admin/v1",
      "",
    );
    if (path === "/partners/session") return r.fulfill({json:{username:"admin",telegram_id:101,permissions:[],is_super_admin:true,owner_allowed:false,ledger_mode:"test"}});
    if (path === "/partners/media")
      return r.fulfill({
        status: 503,
        json: { detail: "Файл временно не сохранён" },
      });
    if (path === "/partners/summary")
      return r.fulfill({
        json: {
          is_test: true,
          owners_count: 1,
          bots_count: 1,
          active_bots_count: 1,
          sales_count: 2,
          sales_usd: "100.00",
          owner_income_usd: "72.00",
          platform_income_usd: "24.00",
          pending_payouts: 0,
          queue_depth: 0,
        },
      });
    if (path === "/partners/catalog") return r.fulfill({ json: pageOf([]) });
    return r.fulfill({ json: null });
  });
  await page.goto(`${origin}/admin.html`);
  await page
    .getByRole("button", {
      name: /^Кружочки/,
    })
    .click();
  await expect(
    page.getByText("Все денежные показатели этого раздела тестовые"),
  ).toBeVisible();
  await page.getByRole("button", { name: "Комплекты", exact: true }).click();
  await page.getByRole("button",{name:"Новый комплект",exact:true}).click();
  await page.getByLabel("Название", { exact: true }).fill("Мой новый кружок");
  await page.getByLabel("Видео MP4 до 20 МиБ каждый").setInputFiles({
    name: "circle.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.from("test"),
  });
  await page
    .getByRole("button", { name: "Загрузить видео", exact: true })
    .click();
  await expect(
    page.getByText("Файл временно не сохранён", { exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Название", { exact: true })).toHaveValue(
    "Мой новый кружок",
  );
});

test("Partners admin resets pagination when switching to a shorter ledger", async ({ page }) => {
  const livePages = [];
  await page.route("**/api/admin/v1/**", async (r) => {
    const url = new URL(r.request().url());
    if (url.pathname.endsWith("/partners/session"))
      return r.fulfill({ json: { permissions: ["analytics.view"], is_super_admin: false, ledger_mode: "test" } });
    if (!url.pathname.endsWith("/partners/payouts")) return r.fulfill({ json: null });
    const isTest = url.searchParams.get("mode") === "test";
    const page = Number(url.searchParams.get("page"));
    if (!isTest) livePages.push(page);
    const total = isTest ? 26 : 1;
    const items = Array.from({ length: Math.max(0, Math.min(25, total - (page - 1) * 25)) }, (_, index) => ({
      id: (page - 1) * 25 + index + 1,
      amount_usd: "10.00", created_at: "2026-11-03T10:00:00Z", status: "requested", is_test: isTest,
      recipient_telegram_id: 303, provider: "crypto_pay", original_currency: "USDT",
      original_amount: null, valuation_kind: isTest ? "test" : "actual_usd", rate_snapshot: {},
    }));
    return r.fulfill({ json: { items, total, page, page_size: 25 } });
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("button", { name: /^Кружочки/ }).click();
  await page.getByRole("navigation", { name: "Разделы GramlyPartners" })
    .getByRole("button", { name: "Выплаты", exact: true }).click();
  const pagination = page.getByRole("navigation", { name: "Страницы списка" });
  await pagination.getByRole("button", { name: "Далее", exact: true }).click();
  await expect(pagination).toContainText("2 / 2");
  await page.getByRole("combobox", { name: "Учёт", exact: true }).selectOption("live");
  await expect(pagination).toContainText("1 / 1");
  await expect(page.locator(".partners-admin-record--payouts")).toHaveCount(1);
  expect(livePages).toContain(1);
  expect(livePages.every(page => page === 1)).toBe(true);
});

test("admin creates a draft with opaque media ID and publishes with revision", async ({
  page,
}) => {
  const items = [];
  await page.route("**/api/admin/v1/**", async (r) => {
    const path = new URL(r.request().url()).pathname.replace(
      "/api/admin/v1",
      "",
    );
    if (path === "/partners/session") return r.fulfill({json:{username:"admin",telegram_id:101,permissions:[],is_super_admin:true,owner_allowed:false,ledger_mode:"test"}});
    if (path === "/partners/media")
      return r.fulfill({
        json: {
          id: mediaId,
          preview_url: `/api/admin/v1/partners/media/${mediaId}`,
          size_bytes: 4,
          content_type: "video/mp4",
        },
      });
    if (path === `/partners/media/${mediaId}`)
      return r.fulfill({ contentType: "video/mp4", body: Buffer.from("test") });
    if (path === "/partners/summary")
      return r.fulfill({
        json: {
          is_test: true,
          owners_count: 1,
          bots_count: 1,
          active_bots_count: 1,
          sales_count: 0,
          sales_usd: "0.00",
          owner_income_usd: "0.00",
          platform_income_usd: "0.00",
          pending_payouts: 0,
          queue_depth: 0,
        },
      });
    if (path === "/partners/catalog" && r.request().method() === "POST") {
      const body = r.request().postDataJSON();
      expect(body.media_ids).toEqual([mediaId]);
      expect(body.storage_key).toBeUndefined();
      items.push({
        id: 12,
        ...body,
        state: "draft",
        revision: 1, publication_version:1,price_usd:null,preview_urls:[`/api/admin/v1/partners/media/${mediaId}`],
        preview_url: `/api/admin/v1/partners/media/${mediaId}`,
      });
      return r.fulfill({ json: items[0] });
    }
    if(path==="/partners/catalog/12/price") {
      const body=r.request().postDataJSON();expect(body.revision).toBe(1);expect(body.price_usd).toBe("5.00");
      items[0]={...items[0],price_usd:body.price_usd,revision:2};return r.fulfill({json:items[0]});
    }
    if (path === "/partners/catalog/12" && r.request().method() === "PATCH") {
      const body = r.request().postDataJSON();
      expect(body.revision).toBe(2);
      expect(body.reason).toBe("Проверено администратором");
      expect(body.media_ids).toBeUndefined();
      items[0] = { ...items[0], ...body, revision: 3 };
      return r.fulfill({ json: items[0] });
    }
    return r.fulfill({
      json: path === "/partners/catalog" ? pageOf(items) : null,
    });
  });
  await page.goto(`${origin}/admin.html`);
  await page
    .getByRole("button", {
      name: /^Кружочки/,
    })
    .click();
  await page.getByRole("button", { name: "Комплекты", exact: true }).click();
  await page.getByRole("button",{name:"Новый комплект",exact:true}).click();
  await page.getByLabel("Название", { exact: true }).fill("Первый кружок");
  await page.getByLabel("Видео MP4 до 20 МиБ каждый").setInputFiles({
    name: "circle.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.from("test"),
  });
  await page
    .getByRole("button", { name: "Загрузить видео", exact: true })
    .click();
  await expect(
    page.getByText("Загружено 1 из 1.", { exact: false }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Сохранить черновик", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Первый кружок", exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Видео MP4 до 20 МиБ каждый")).not.toBeVisible();
  await expect(page.getByRole("button",{name:"Опубликовать",exact:true})).toBeDisabled();
  await page.getByRole("button",{name:"Задать цену",exact:true}).click();
  let dialog=page.getByRole("dialog");
  await dialog.getByLabel("Цена, USD",{exact:true}).fill("5.00");
  await dialog.getByLabel("Причина",{exact:true}).fill("Базовая цена");
  await dialog.getByRole("button",{name:"Подтвердить",exact:true}).click();
  await expect(dialog).not.toBeVisible();
  await page.getByRole("button",{name:"Опубликовать",exact:true}).click();
  dialog=page.getByRole("dialog");
  await dialog.getByLabel("Причина",{exact:true}).fill("Проверено администратором");
  await dialog.getByRole("button",{name:"Подтвердить",exact:true}).click();
  await expect(dialog).not.toBeVisible();
  await expect(page.getByText("Опубликован · порядок 0",{exact:true})).toBeVisible();
});

test("Кружочки replaces the partner tools and lets operators configure notification templates", async ({ page }) => {
  let notice = {id:1,kind:"recurring",enabled: true, message: "В «Кружочках» тебя ждут анкеты и видео 👀"};
  await page.setViewportSize({ width: 390, height: 820 });
  await page.route("**/api/admin/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/admin/v1/partners", "");
    if (path === "/circles/categories") return route.fulfill({json:{items:[
      {id:"female",name:"Женская"},{id:"male",name:"Мужская"},{id:"alt",name:"Альтушки"}]}});
    if (path === "/session") {
      return route.fulfill({json: {username: "editor", permissions: ["content.view", "content.edit"],
        owner_allowed: false, is_super_admin: false, ledger_mode: "test", circles_enabled: true}});
    }
    if (path === "/circles/emoji") {
      return route.fulfill({json: [{role: "notice", id: "5458603043203327669", fallback: "🔔"}]});
    }
    if(path === "/circles/notifications/policy")return route.fulfill({json:{enabled:true,new_tasks:true,new_clips:true,recurring:true,runtime_enabled:true}});
    if(path === "/circles/notifications/templates")return route.fulfill({json:[notice]});
    if (path === "/circles/notifications/templates/1") {
      if (request.method() === "PUT") {
        expect(request.headers()["x-gramly-admin-request"]).toBe("1");
        expect(request.headers()["idempotency-key"]).toBeTruthy();
        notice = {...notice,...request.postDataJSON()};
      }
      return route.fulfill({json: notice});
    }
    return route.fulfill({json: {items: [], page: 1, has_more: false}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation", {name: "Разделы администрирования"}).getByRole("button", {name: /^Кружочки/}).click();
  const nav = page.getByRole("navigation", {name: "Разделы магазина"});
  await expect(nav.getByRole("button", {name: "Покупки"})).toHaveCount(0);
  await nav.getByRole("button", {name: "Уведомления", exact: true}).click();
  await expect(page.getByLabel("Включить рассылку неактивным")).toHaveCount(0);
  await expect(page.getByLabel("Расписание по Москве")).toHaveCount(0);
  await page.getByRole("button", {name:"Шаблоны",exact:true}).click();
  const message = page.getByLabel("Текст уведомления", {exact: true});
  await message.fill("😀 Анкеты\n");
  await message.evaluate(input => input.setSelectionRange(3, 9));
  await page.getByRole("button", {name: "Жирный", exact: true}).click();
  await message.evaluate(input => input.setSelectionRange(input.value.length, input.value.length));
  await page.getByRole("button", {name: "Премиум-эмодзи", exact: true}).click();
  await page.getByRole("button", {name: "Уведомление", exact: true}).click();
  await expect(page.locator(".circles-rich-preview strong")).toHaveText("Анкеты");
  const saved = page.waitForResponse(response => response.url().endsWith("/circles/notifications/templates/1") &&
    response.request().method() === "PUT");
  await page.getByRole("button", {name: "Сохранить шаблон", exact: true}).click();
  await saved;
  expect(notice).toMatchObject({enabled: true, message: "😀 Анкеты\n🔔", rich_text: {message: [
    {type: "bold", offset: 3, length: 6},
    {type: "custom_emoji", offset: 10, length: 2, custom_emoji_id: "5458603043203327669"},
  ]}});
  await expect(nav.getByRole("button", {name: "Выплаты"})).toHaveCount(0);
});

test("Кружочки saves an author photo and publishes with a single confirmation", async ({ page }) => {
  const author = {id: 1, name: "Автор", gender: "female", teaser: "Публичное описание",
    profile: "Полная анкета", published: true, resale_allowed: false};
  let savedAuthor;
  const authorReads = [];
  await page.route("**/api/admin/v1/**", async route => {
    const request = route.request();
    const { pathname, search } = new URL(request.url());
    const path = pathname.replace("/api/admin/v1/partners", "");
    if (path === "/circles/authors" && request.method() === "GET") authorReads.push(search);
    if (path === "/circles/categories") return route.fulfill({json:{items:[
      {id:"female",name:"Женская"},{id:"male",name:"Мужская"},{id:"alt",name:"Альтушки"}]}});
    if (path === "/session") {
      return route.fulfill({json: {username: "editor", permissions: ["content.view", "content.edit", "pricing.manage"],
        owner_allowed: false, is_super_admin: false, ledger_mode: "test", circles_enabled: true}});
    }
    if (path === "/media" && search === "?kind=photo") {
      expect(request.method()).toBe("POST");
      expect(request.headers()["content-type"]).toContain("multipart/form-data");
      return route.fulfill({json: {id: "photo-1", preview_url: "/api/admin/v1/partners/media/photo-1"}});
    }
    if (path === "/circles/authors/1") {
      savedAuthor = request.postDataJSON();
      return route.fulfill({json: {...author, ...savedAuthor}});
    }
    return route.fulfill({json: {items: path === "/circles/authors" ? [author] : [], page: 1, has_more: false}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation", {name: "Разделы администрирования"}).getByRole("button", {name: /^Кружочки/}).click();
  await page.getByRole("button", {name: "Анкеты авторов", exact: true}).click();
  await page.getByRole("button", {name: "Редактировать", exact: true}).click();
  await expect(page.locator('input[name="resale_allowed"]')).toHaveCount(0);
  await expect(page.getByRole("checkbox", {name: /Опубликовать/})).toBeChecked();
  await page.getByLabel("Фото автора").setInputFiles({name: "photo.png", mimeType: "image/png",
    buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO/a5z8AAAAASUVORK5CYII=", "base64")});
  await expect(page.getByAltText("Предпросмотр фото автора")).toBeVisible();
  await page.getByLabel("Контакт автора в Telegram").fill("@AuthorContact");
  await page.getByLabel("Описание анкеты", {exact: true}).fill("Видно до покупки\nЕщё строка");
  await page.getByLabel("Цена, Stars").fill("27");
  await page.getByLabel("Цена, ₽").fill("109,90");
  await page.getByRole("button", {name: "Сохранить", exact: true}).click();
  await expect(page.getByRole("heading", {name: "Редактировать анкету"})).toHaveCount(0);
  await expect.poll(() => authorReads.filter(query => query === "?page=1").length).toBeGreaterThanOrEqual(2);
  expect(authorReads.every(query => query === "?page=1")).toBe(true);
  expect(savedAuthor).toMatchObject({photo_id:"photo-1", telegram_username:"AuthorContact",
    published:true, resale_allowed:true, teaser:"Видно до покупки\nЕщё строка",
    stars_price:27, rub_price_cents:10990});
});

test("Кружочки opens video moderation without losing filters and retries preparation", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 });
  const author = {id: 1, name: "Анна"};
  const clip = {id: 7, author_id: 1, author_name: "Анна", title: "Пример", media_id: "media-7",
    preview_url: "/example.mp4", duration_seconds: 60, was_trimmed: true, size_bytes: 1048576,
    created_at: "2026-11-16T12:00:00Z", status: "draft"};
  const attempts = [];
  let filter;
  await page.route("**/api/admin/v1/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/admin/v1/partners", "");
    if (path === "/circles/categories") return route.fulfill({json:{items:[
      {id:"female",name:"Женская"},{id:"male",name:"Мужская"},{id:"alt",name:"Альтушки"}]}});
    if (path === "/session") return route.fulfill({json: {username: "editor",
      permissions: ["content.view", "content.edit"], owner_allowed: false,
      is_super_admin: false, ledger_mode: "test", circles_enabled: true}});
    if (path === "/media") {
      attempts.push(request.headers()["idempotency-key"]);
      return attempts.length === 1
        ? route.fulfill({status: 503, json: {detail: "Не удалось обработать видео"}})
        : route.fulfill({json: {id: "media-8", preview_url: "/example.mp4",
          duration_seconds: 60, was_trimmed: true, size_bytes: 1048576}});
    }
    if (path === "/circles/clips/7") {
      expect(request.postDataJSON()).toMatchObject({status: "published", media_id: "media-8", author_id: 1});
      return route.fulfill({json: {...clip, status: "published"}});
    }
    if (path === "/circles/clips") filter = url.searchParams;
    return route.fulfill({json: {page: 1, has_more: false,
      items: path === "/circles/clips" ? [clip] : path === "/circles/authors" ? [author] : []}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation", {name: "Разделы администрирования"})
    .getByRole("button", {name: /^Кружочки/}).click();
  await page.getByRole("searchbox", {name: "Автор", exact: true}).fill("Анна");
  await page.getByRole("button", {name: "Найти", exact: true}).click();
  await page.getByLabel("Публикация", {exact: true}).selectOption("draft");
  await expect.poll(() => filter?.get("status")).toBe("draft");
  expect(filter.get("q")).toBe("Анна");
  const button = page.getByRole("button", {name: "Проверить", exact: true});
  await button.focus();
  await page.keyboard.press("Enter");
  const sheet = page.getByRole("dialog", {name: "Модерация кружка"});
  await expect(sheet.getByText("Видео обрезано")).toBeVisible();
  await sheet.getByLabel("Выбрать видео").setInputFiles({name: "wide.mov", mimeType: "video/quicktime", buffer: Buffer.from("fixture")});
  await sheet.getByRole("button", {name: "Загрузить и обработать"}).click();
  await expect(sheet.getByRole("alert")).toContainText("Не удалось обработать видео");
  await sheet.getByRole("button", {name: "Повторить загрузку"}).click();
  await expect(sheet.getByText("Готово к проверке")).toBeVisible();
  expect(attempts.length).toBe(2);
  expect(attempts[0]).toBe(attempts[1]);
  await sheet.getByLabel("Состояние").selectOption("published");
  await sheet.getByRole("button", {name: "Сохранить", exact: true}).click();
  await expect(sheet).toHaveCount(0);
  await expect(page.getByLabel("Публикация", {exact: true})).toHaveValue("draft");
});

test("Кружочки keeps the author form across a permission denial and reauthentication", async ({ page }) => {
  const authorPath = "/circles/authors";
  let signedIn = true;
  let sessions = 0;
  const attempts = [];
  await page.route("**/api/admin/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/admin/v1/partners", "");
    if (path === "/circles/categories") return route.fulfill({json:{items:[
      {id:"female",name:"Женская"},{id:"male",name:"Мужская"},{id:"alt",name:"Альтушки"}]}});
    if (path === "/session") {
      sessions++;
      if (!signedIn) return route.fulfill({status: 401});
      return route.fulfill({json: {username: "editor", permissions: ["analytics.view", "content.view", "content.edit"],
        owner_allowed: false, is_super_admin: false, ledger_mode: "test", circles_enabled: true}});
    }
    if (path === "/circles/purchases") return route.fulfill({json: {
      items: [], page: 1, has_more: false, paid: 0, revenue_usd: "0.00", review: 0, popular: [],
    }});
    if (path === "/circles/emoji") return route.fulfill({status: 403, json: {detail: "Нет доступа к эмодзи"}});
    if (path === authorPath && request.method() === "POST") {
      attempts.push({key: request.headers()["idempotency-key"], body: request.postDataJSON()});
      if (attempts.length === 1) {
        signedIn = false;
        return route.fulfill({status: 401});
      }
      return route.fulfill({json: {id: 1, ...attempts.at(-1).body}});
    }
    return route.fulfill({json: {items: [], page: 1, has_more: false}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation", {name: "Разделы администрирования"}).getByRole("button", {name: /^Кружочки/}).click();
  const nav = page.getByRole("navigation", {name: "Разделы магазина"});
  await nav.getByRole("button", {name: "Кружки", exact: true}).click();
  const catalogue = page.getByRole("navigation", {name: "Управление каталогом"});
  await catalogue.getByRole("button", {name: "Анкеты авторов"}).click();
  await page.reload();
  await expect(catalogue.getByRole("button", {name: "Анкеты авторов"})).toHaveAttribute("aria-pressed", "true");
  await nav.getByRole("button", {name: "Платежи", exact: true}).click();
  await page.goBack();
  await expect(catalogue.getByRole("button", {name: "Анкеты авторов"})).toHaveAttribute("aria-pressed", "true");
  const sessionsBeforeEditor = sessions;

  await page.getByRole("button", {name: "Добавить анкету"}).click();
  await expect(page.getByRole("alert")).toContainText("Нет доступа к эмодзи");
  expect(sessions).toBe(sessionsBeforeEditor);
  await page.getByLabel("Имя автора", {exact: true}).fill("Анна");
  await page.getByLabel("Описание анкеты", {exact: true}).fill("Видно всем");
  await page.getByLabel("Полная анкета", {exact: true}).fill("Только покупателю");
  const save = page.getByRole("button", {name: "Сохранить", exact: true});
  await save.click();
  await expect(page.getByRole("region", {name: "Сессия админки"})).toBeVisible();
  await expect(save).toBeHidden();

  signedIn = true;
  await page.getByRole("button", {name: "Проверить сессию"}).click();
  await expect(page.getByLabel("Описание анкеты", {exact: true})).toHaveValue("Видно всем");
  await expect(page.getByLabel("Полная анкета", {exact: true})).toHaveValue("Только покупателю");
  await save.click();
  await expect(page.getByRole("heading", {name: "Добавить анкету"})).toHaveCount(0);
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual(attempts[0]);
});

test("Кружочки loads a linked emoji pack and saves its Telegram ID", async ({ page }) => {
  let saved;
  await page.route("**/api/admin/v1/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    if (path.endsWith("/session")) return route.fulfill({json: {username:"fixture",
      permissions:["content.view","content.edit"],circles_enabled:true,ledger_mode:"test"}});
    if (path.endsWith("/editor/emoji-sets")) {
      expect(url.searchParams.get("link")).toBe("https://t.me/addemoji/NewsEmoji");
      return route.fulfill({json:{title:"Новостной набор",items:[{id:"123456789",emoji:"😀",format:"webp"}]}});
    }
    if (path.includes("/editor/emoji/")) return route.fulfill({contentType:"image/png",
      body:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO/a5z8AAAAASUVORK5CYII=","base64")});
    if (path.endsWith("/circles/emoji")) return route.fulfill({json:[]});
    if(path.endsWith("/circles/notifications/policy"))return route.fulfill({json:{enabled:true,new_tasks:true,new_clips:true,recurring:true,runtime_enabled:true}});
    if(path.endsWith("/circles/notifications/templates"))return route.fulfill({json:[{id:1,kind:"task",enabled:true,message:"Текст",rich_text:{message:[]}}]});
    if (path.endsWith("/circles/notifications/templates/1")) {
      if (req.method()==="PUT") saved=req.postDataJSON();
      return route.fulfill({json:saved??{enabled:false,interval_hours:4,message:"Текст"}});
    }
    return route.fulfill({json:{items:[],page:1,has_more:false}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation",{name:"Разделы администрирования"}).getByRole("button",{name:/^Кружочки/}).click();
  await page.getByRole("navigation",{name:"Разделы магазина"}).getByRole("button",{name:"Уведомления",exact:true}).click();
  await page.getByRole("button",{name:"Шаблоны",exact:true}).click();
  await page.getByRole("button",{name:"Премиум-эмодзи",exact:true}).click();
  await page.getByLabel("Ссылка на набор эмодзи").fill("https://t.me/addemoji/NewsEmoji");
  await page.getByRole("button",{name:"Загрузить набор",exact:true}).click();
  await expect(page.getByText("Новостной набор",{exact:true})).toBeVisible();
  await expect(page.getByRole("group",{name:"Премиум-эмодзи"}).getByRole("img",{name:"😀"}).first()).toBeVisible();
  await page.getByRole("button",{name:"😀",exact:true}).click();
  await page.getByRole("button",{name:"Сохранить шаблон",exact:true}).click();
  await expect.poll(()=>saved?.rich_text.message[0]?.custom_emoji_id).toBe("123456789");
});

for (const entry of ["author", "main"])
test(`Кружочки creates categories and retries only failed batch files from ${entry}`, async ({page}) => {
  await page.setViewportSize({width:entry === "main" ? 390 : 1440,height:932});
  let categories=[{id:"female",name:"Женская"},{id:"male",name:"Мужская"},{id:"alt",name:"Альтушки"}];
  const author={id:1,name:"Автор",gender:"alt",teaser:"Описание",profile:"Полная анкета",published:true};
  let failed=true;
  const uploads=[];
  const drafts=[];
  await page.route("**/api/admin/v1/**",async route=>{
    const request=route.request(),url=new URL(request.url()),path=url.pathname.replace("/api/admin/v1/partners","");
    if(path==="/session") return route.fulfill({json:{username:"fixture",
      permissions:["content.view","content.edit","pricing.manage"],circles_enabled:true,ledger_mode:"test"}});
    if(path==="/circles/categories"){
      if(request.method()==="POST"){
        const item={id:"costume",name:request.postDataJSON().name};
        categories.push(item); return route.fulfill({json:item});
      }
      return route.fulfill({json:{items:categories}});
    }
    if(path==="/circles/emoji")return route.fulfill({json:[]});
    if(path==="/media"){
      const key=request.headers()["idempotency-key"];
      uploads.push(key);
      if(uploads.length===2 && failed){failed=false;return route.fulfill({status:503,json:{detail:"Попробуйте ещё раз"}});}
      return route.fulfill({json:{id:"m-"+key,preview_url:"/preview.mp4"}});
    }
    if(path==="/circles/clips" && request.method()==="POST"){
      const body=request.postDataJSON(); drafts.push(body);return route.fulfill({json:{id:drafts.length,...body}});
    }
    return route.fulfill({json:{items:path==="/circles/authors"?[author]:[],page:1,has_more:false}});
  });
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("navigation",{name:"Разделы администрирования"}).getByRole("button",{name:/^Кружочки/}).click();
  const nav=page.getByRole("navigation",{name:"Разделы магазина"});
  await nav.getByRole("button",{name:"Кружки",exact:true}).click();
  await page.getByRole("button",{name:"Категории",exact:true}).click();
  await expect(page.getByRole("listitem").filter({hasText:"Альтушки"})).toBeVisible();
  await page.getByLabel("Название категории").fill("Косплей");
  await page.getByRole("button",{name:"Добавить категорию"}).click();
  await expect(page.getByRole("listitem").filter({hasText:"Косплей"})).toBeVisible();
  await page.getByRole("button",{name:"Анкеты авторов",exact:true}).click();
  await page.getByRole("button",{name:"Редактировать",exact:true}).click();
  await expect(page.getByLabel("Категория",{exact:true})).toHaveValue("alt");
  await expect(page.getByRole("option",{name:"Косплей",exact:true})).toHaveCount(1);
  await page.getByRole("button",{name:"Отмена",exact:true}).click();
  if (entry === "author") await page.getByRole("button",{name:"Кружки автора"}).click();
  else {
    await page.getByRole("navigation",{name:"Управление каталогом"}).getByRole("button",{name:"Кружки",exact:true}).click();
    await page.getByRole("button",{name:"Загрузить несколько кружков",exact:true}).click();
  }
  const batch=page.getByRole("region",{name:"Массовая загрузка кружков"});
  await batch.getByLabel("Добавить видео").setInputFiles([
    {name:"Первый.mp4",mimeType:"video/mp4",buffer:Buffer.from("first")},
    {name:"Второй.mp4",mimeType:"video/mp4",buffer:Buffer.from("second")},
    {name:"Третий.mp4",mimeType:"video/mp4",buffer:Buffer.from("third")},
  ]);
  const shared=batch.getByRole("group",{name:"Общие параметры"});
  await batch.getByLabel("Автор по умолчанию",{exact:true}).selectOption("1");
  for(const field of ["Автор","Цена Crypto Pay","Цена Stars","Цена в рублях"])
    await shared.getByRole("checkbox",{name:field,exact:true}).check();
  await shared.getByLabel("Crypto Pay, USD",{exact:true}).fill("2.50");
  await shared.getByLabel("Stars",{exact:true}).fill("100");
  await shared.getByLabel("Цена, ₽",{exact:true}).fill("250");
  if(entry === "author") {
    await shared.getByRole("checkbox",{name:"Состояние",exact:true}).check();
    await shared.getByRole("combobox",{name:"Состояние",exact:true}).selectOption("published");
  }
  await shared.getByRole("button",{name:"Применить параметры",exact:true}).click();
  await page.getByRole("dialog").getByRole("button",{name:"Применить",exact:true}).click();
  await batch.getByRole("button",{name:"Загрузить выбранные",exact:true}).click();
  await page.getByRole("dialog").getByRole("button",{name:"Загрузить",exact:true}).click();
  await expect(batch.getByText("Кружок сохранён",{exact:true})).toHaveCount(2);
  await batch.getByRole("button",{name:"Повторить выбранные незавершённые",exact:true}).click();
  await page.getByRole("dialog").getByRole("button",{name:"Загрузить",exact:true}).click();
  await expect(batch.getByText("Кружок сохранён",{exact:true})).toHaveCount(3);
  expect(uploads).toHaveLength(4);
  expect(uploads[3]).toBe(uploads[1]);
  expect(drafts.map(x=>x.title).sort()).toEqual(["Второй","Первый","Третий"]);
  expect(drafts.every(x=>x.author_id===1 && x.status===(entry === "author" ? "published" : "draft"))).toBe(true);
});
