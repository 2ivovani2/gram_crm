import { test, expect } from "@playwright/test";
import { origin, setup, pageOf, bot, dashboard } from "./partners-fixtures.js";
import { team, bundle, mediaIds, nav } from "./partners-team-fixtures.js";
test.skip(!origin, "Local Partners Vite server required");
for (const width of [390, 430, 1440])
  test(`Hello-admin read-only ${width}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 932 });
      const { seen } = await team(page);
      await expect(
        page.getByRole("heading", { name: bundle.title, exact: true }),
      ).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Новый комплект", exact: true }),
      ).not.toBeVisible();
      await expect(
        page.getByRole("button", { name: "Задать цену", exact: true }),
      ).not.toBeVisible();
      await expect(
        nav(page).getByRole("button", { name: "Сотрудники", exact: true }),
      ).not.toBeVisible();
      await nav(page)
        .getByRole("button", { name: "Назначения", exact: true })
        .click();
      await expect(
        page.getByText("4 из 15 комплектов", { exact: true }),
      ).toBeVisible();
      await expect(page.getByText(/Ожидают: 11/)).toBeVisible();
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBe(true);
      await page.screenshot({
        path: testInfo.outputPath("team-assignments.png"),
        fullPage: true,
      });
      await nav(page)
        .getByRole("button", { name: "Уведомления", exact: true })
        .click();
      await expect(
        page.getByText("Повтор комплекта: нужно больше нового контента.", {
          exact: true,
        }),
      ).toBeVisible();
      await expect(page.getByText("must not render")).not.toBeVisible();
      expect(
        seen.some((p) =>
          ["/summary", "/dashboard", "/sales", "/payouts", "/programs"].includes(
            p,
          ),
        ),
      ).toBe(false);
    });

for (const collected_at of ["2026-11-04T09:00:00Z", null])
  test(`hello-admin marks stale summary without inventing measurement time ${collected_at}`, async ({ page }) => {
    await team(page, { permissions: ["analytics.view"], handler: async (r, path) => {
      if (path !== "/summary") return false;
      await r.fulfill({ json: { is_test: true, owners_count: 1, bots_count: 1, active_bots_count: 1,
        sales_count: 1, sales_usd: "10.01", owner_income_usd: "7.51", platform_income_usd: "2.50",
        pending_payouts: 0, queue_depth: 0, stale: true, collected_at } });
      return true;
    } });
    const notice = page.getByRole("status", { name: "Актуальность статистики" });
    await expect(notice).toContainText("Статистика устарела");
    if (collected_at) {
      await expect(notice.locator("time")).toHaveAttribute("datetime", collected_at);
      await expect(notice).toContainText("12:00");
    } else {
      await expect(notice).toContainText("Время последнего замера не указано.");
      await expect(notice.locator("time")).toHaveCount(0);
    }
    await expect(page.locator(".partners-admin-metrics")).toContainText("10,01");
  });

test("bundle upload resumes one failed file and creates immutable ordered media IDs", async ({
  page,
}) => {
  const attempts = [],
    items = [];
  let secondFailed = false,
    created;
  await team(page, {
    permissions: ["content.view", "content.edit"],
    handler: async (r, path) => {
      if (path === "/catalog" && r.request().method() === "GET") {
        await r.fulfill({ json: pageOf(items) });
        return true;
      }
      if (path === "/media") {
        const payload = r.request().postData();
        const second = payload.includes('filename="two.mp4"');
        attempts.push({
          second,
          key: (await r.request().allHeaders())["idempotency-key"],
        });
        if (second && !secondFailed) {
          secondFailed = true;
          await r.fulfill({
            status: 503,
            json: { detail: "Второй файл временно не загружен" },
          });
          return true;
        }
        await r.fulfill({
          json: {
            id: mediaIds[second ? 1 : 0],
            preview_url: `/api/admin/v1/partners/media/${mediaIds[second ? 1 : 0]}`,
            size_bytes: 4,
            content_type: "video/mp4",
          },
        });
        return true;
      }
      if (path === "/catalog" && r.request().method() === "POST") {
        created = r.request().postDataJSON();
        items.push({ ...bundle, ...created, price_usd: null });
        await r.fulfill({ json: items[0] });
        return true;
      }
      return false;
    },
  });
  await page
    .getByRole("button", { name: "Новый комплект", exact: true })
    .click();
  await page.getByLabel("Название", { exact: true }).fill("Два видео");
  await page.getByLabel("Видео MP4 до 20 МиБ каждый").setInputFiles([
    { name: "one.mp4", mimeType: "video/mp4", buffer: Buffer.from("one") },
    { name: "two.mp4", mimeType: "video/mp4", buffer: Buffer.from("two") },
  ]);
  await page
    .getByRole("button", { name: "Загрузить видео", exact: true })
    .click();
  await expect(
    page.getByText("Второй файл временно не загружен", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText(/Загружено 1 из 2/)).toBeVisible();
  await page
    .getByRole("button", { name: "Загрузить видео", exact: true })
    .click();
  await expect(page.getByText(/Загружено 2 из 2/)).toBeVisible();
  await page
    .getByRole("button", { name: "Сохранить черновик", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Два видео", exact: true }),
  ).toBeVisible();
  expect(created.media_ids).toEqual(mediaIds);
  expect(created.storage_key).toBeUndefined();
  expect(created.media_id).toBeUndefined();
  expect(attempts.map((x) => x.second)).toEqual([false, true, true]);
  expect(attempts[1].key).toBe(attempts[2].key);
  await page
    .getByRole("button", { name: "Редактировать", exact: true })
    .click();
  await expect(page.getByLabel("Видео MP4 до 20 МиБ каждый")).not.toBeVisible();
  await expect(
    page.getByText(
      "Видео неизменяемы. Для другого состава создайте новый комплект.",
      { exact: true },
    ),
  ).toBeVisible();
});

test("publication and pricing are separately gated and a409 preserves price input", async ({
  page,
}) => {
  const calls = [];
  await team(page, {
    permissions: ["content.view", "pricing.manage"],
    handler: async (r, path) => {
      if (path === "/catalog/12/price") {
        calls.push({
          body: r.request().postDataJSON(),
          headers: await r.request().allHeaders(),
        });
        await r.fulfill({ status: 409, json: { detail: "Ревизия устарела" } });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByRole("button", { name: "Опубликовать", exact: true }),
  ).not.toBeVisible();
  await expect(
    page.getByRole("button", { name: "Редактировать", exact: true }),
  ).not.toBeVisible();
  await page.getByRole("button", { name: "Задать цену", exact: true }).click();
  const d = page.getByRole("dialog");
  await d.getByLabel("Цена, USD", { exact: true }).fill("7.50");
  await d.getByLabel("Причина", { exact: true }).fill("Новая цена");
  await d.getByRole("button", { name: "Подтвердить", exact: true }).click();
  await expect(d.getByText(/Ревизия устарела/)).toBeVisible();
  await expect(d.getByLabel("Цена, USD", { exact: true })).toHaveValue("7.50");
  await expect(d.getByLabel("Причина", { exact: true })).toHaveValue(
    "Новая цена",
  );
  await d.getByRole("button", { name: "Подтвердить", exact: true }).click();
  expect(calls[0].body).toMatchObject({
    price_usd: "7.50",
    revision: 1,
    reason: "Новая цена",
  });
  expect(calls[0].headers["idempotency-key"]).toBe(
    calls[1].headers["idempotency-key"],
  );
  expect(calls[0].headers["x-gramly-admin-request"]).toBe("1");
  expect(calls[0].headers["x-csrf-token"]).toBeUndefined();
});

test("individual employee flags preserve protected root and create with revision0", async ({
  page,
}) => {
  let saved;
  await team(page, {
    permissions: ["access.manage"],
    handler: async (r, path) => {
      if (path === "/members") {
        await r.fulfill({
          json: {
            items: [
              {
                telegram_id: 101,
                sso_username: "root",
                permissions: [],
                active: true,
                revision: 0,
                is_super_admin: true,
              },
            ],
          },
        });
        return true;
      }
      if (path === "/members/202") {
        saved = r.request().postDataJSON();
        await r.fulfill({
          json: {
            telegram_id: 202,
            ...saved,
            revision: 1,
            is_super_admin: false,
          },
        });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByText("Защищённый администратор", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Изменить права", exact: true }),
  ).not.toBeVisible();
  await page
    .getByRole("button", { name: "Добавить сотрудника", exact: true })
    .click();
  const d = page.getByRole("dialog");
  await d.getByLabel("Telegram ID", { exact: true }).fill("202");
  await d
    .getByLabel("Логин SSO, необязательно", { exact: true })
    .fill("operator");
  await d
    .getByRole("checkbox", {
      name: "Просмотр комплектов и назначений",
      exact: true,
    })
    .check();
  await d
    .getByRole("checkbox", { name: "Публикация комплектов", exact: true })
    .check();
  await d.getByLabel("Причина", { exact: true }).fill("Новая задача");
  await d.getByRole("button", { name: "Подтвердить", exact: true }).click();
  await expect(d).not.toBeVisible();
  expect(saved).toMatchObject({
    revision: 0,
    active: true,
    sso_username: "operator",
    permissions: ["content.view", "content.publish"],
  });
});

test("settlements show Crypto Pay read-only and ignore legacy Stars controls", async ({ page }) => {
  const methods = [];
  await team(page, {
    permissions: ["pricing.manage"],
    handler: async (r, path) => {
      if (path !== "/settings") return false;
      methods.push(r.request().method());
      await r.fulfill({ json: {
        stars_usd_rate: "0.013", stars_enabled: true, revision: 1,
        minimum_payout_usd: "10.00", payment_environment: "live", crypto_pay_enabled: true,
      } });
      return true;
    },
  });
  await expect(page.locator(".partners-settings-summary")).toContainText("10,00");
  await expect(page.locator(".partners-settings-summary")).toContainText("Crypto Pay");
  await expect(page.locator(".partners-settings-summary")).toContainText("Включён");
  await expect(page.getByLabel("Нетто USD за 1 Star", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Сохранить курс", exact: true })).toHaveCount(0);
  await expect(page.getByRole("main")).not.toContainText("Stars");
  expect(methods.length).toBeGreaterThan(0);
  expect(methods.every(method => method === "GET")).toBe(true);
});

test("analytics-only employee gets analytics without content APIs and sees unknown Stars fee", async ({
  page,
}) => {
  const { seen } = await team(page, {
    permissions: ["analytics.view"],
    mode: "live",
    handler: async (r, path) => {
      if (path === "/summary") {
        await r.fulfill({
          json: {
            is_test: false,
            owners_count: 1,
            bots_count: 1,
            active_bots_count: 1,
            sales_count: 1,
            sales_usd: "10.01",
            owner_income_usd: "7.51",
            platform_income_usd: "2.50",
            stars_equivalent_usd: "0.00",
            pending_payouts: 0,
            queue_depth: 0,
          },
        });
        return true;
      }
      if (path === "/sales") {
        await r.fulfill({
          json: pageOf([
            {
              id: 1,
              created_at: "2026-11-03T10:00:00Z",
              bot_id: 7,
              bot_title: bot.title,
              program_name: "Кружки",
              buyer_username: null,
              gross_usd: "10.01",
              gateway_fee_usd: null,
              owner_income_usd: "7.51",
              platform_income_usd: "2.50",
              status: "confirmed",
              is_test: false,
              provider: "telegram_stars",
              original_currency: "XTR",
              original_amount: "770",
              valuation_kind: "stars_estimate",
              rate_snapshot: { net_usd_per_star: "0.013", stars: 770 },
            },
          ]),
        });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByText("Реальный учёт.", { exact: false }),
  ).toBeVisible();
  await expect(page.getByRole("status", { name: "Актуальность статистики" })).toHaveCount(0);
  await expect(page.getByRole("main")).not.toContainText("Stars");
  await expect(
    nav(page).getByRole("button", { name: "Комплекты", exact: true }),
  ).not.toBeVisible();
  await nav(page).getByRole("button", { name: "Продажи", exact: true }).click();
  await expect(page.getByText("Неизвестна", { exact: true })).toBeVisible();
  await expect(page.getByText(/770 Stars/)).toBeVisible();
  await expect(page.getByText(/Расчётный эквивалент USD/)).toBeVisible();
  expect(seen.some((p) => p === "/catalog" || p === "/bots")).toBe(false);
});

test("live owner balance preserves historical Stars valuation without offering advances", async ({
  page,
}) => {
  let posted;
  await setup(page, {
    session: { ledger_mode: "live" },
    routeOverride: async (r, path) => {
      if (path === "/dashboard") {
        expect(new URL(r.request().url()).searchParams.get("mode")).toBe(
          "live",
        );
        await r.fulfill({
          json: {
            ...dashboard,
            is_test: false,
            balance: {
              available_usd: "72.00",
              reserved_usd: "0.00",
              stars_equivalent_usd: "100.00",
            },
          },
        });
        return true;
      }
      if (path === "/payouts" && r.request().method() === "POST") {
        posted = {
          query: new URL(r.request().url()).searchParams.get("mode"),
          body: r.request().postDataJSON(),
        };
        await r.fulfill({
          status: 503,
          json: { detail: "Провайдер временно недоступен" },
        });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByText("Доступный баланс", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText(/Архивная оценка Stars: 100,00/)).toBeVisible();
  await page
    .getByRole("button", { name: "Запросить вывод", exact: true })
    .click();
  await expect(page.locator("#payout-help")).toContainText("Выплата в USDT.");
  await expect(page.locator("#payout-help")).not.toContainText("Stars");
  await page.getByLabel("Сумма, USD", { exact: true }).fill("9.99");
  await expect(
    page.getByRole("button", { name: "Создать заявку на вывод", exact: true }),
  ).toBeDisabled();
  await page.getByLabel("Сумма, USD", { exact: true }).fill("10.00");
  await page
    .getByRole("button", { name: "Создать заявку на вывод", exact: true })
    .click();
  await expect(
    page.getByText("Провайдер временно недоступен", { exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Сумма, USD", { exact: true })).toHaveValue(
    "10.00",
  );
  expect(posted).toEqual({ query: "live", body: { amount_usd: "10.00" } });
});

test("revoked admin access clears protected content and SSO alone grants nothing", async ({
  page,
}) => {
  let revoked = false;
  await team(page, {
    handler: async (r, path) => {
      if (path === "/session" && revoked) {
        await r.fulfill({ status: 403, json: { detail: "Доступ отозван" } });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByRole("heading", { name: bundle.title, exact: true }),
  ).toBeVisible();
  revoked = true;
  await page
    .getByRole("button", { name: "Проверить доступ", exact: true })
    .click();
  await expect(
    page.getByText(
      "Доступ GramlyPartners не назначен. Вход через SSO сам по себе не даёт прав в Partners.",
      { exact: true },
    ),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: bundle.title, exact: true }),
  ).not.toBeVisible();
  await page.route("**/api/admin/v1/**", (r) =>
    r.fulfill({ status: 403, json: { detail: "No individual mapping" } }),
  );
  await page.goto(`${origin}/admin.html`);
  await page.getByRole("button", { name: /^GramlyPartners/ }).click();
  await expect(
    page.getByText(
      "Доступ GramlyPartners не назначен. Вход через SSO сам по себе не даёт прав в Partners.",
      { exact: true },
    ),
  ).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "Разделы администрирования" }),
  ).toBeVisible();
});

test("bots-only employee selects a program by name without unrelated APIs", async ({
  page,
}) => {
  const seen = [];
  let changed;
  await team(page, {
    permissions: ["bots.manage"],
    handler: async (r, path) => {
      seen.push(path);
      if (path === "/bots") {
        await r.fulfill({ json: pageOf([bot]) });
        return true;
      }
      if (path === "/programs") {
        await r.fulfill({
          json: {
            items: [
              {
                id: 2,
                name: "Новая программа",
                slug: "next",
                description: "",
                is_available: true,
                revision: 1,
                category: { name: "Adult 18+", slug: "adult" },
              },
            ],
          },
        });
        return true;
      }
      if (path === "/bots/7/actions") {
        changed = r.request().postDataJSON();
        await r.fulfill({ json: { ...bot, program_id: 2, revision: 3 } });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByRole("heading", { name: bot.title, exact: true }),
  ).toBeVisible();
  expect(seen).not.toContain("/programs");
  await page
    .getByRole("button", { name: "Сменить программу", exact: true })
    .click();
  await page
    .getByRole("combobox", { name: "Новая программа", exact: true })
    .selectOption("2");
  await page.getByRole("button", { name: "Подтвердить", exact: true }).click();
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(changed).toEqual({ action: "switch", revision: 2, program_id: 2 });
  expect(seen.some((x) => x === "/catalog" || x === "/summary")).toBe(
    false,
  );
});

test("analytics can read payout reconciliation without payout mutation controls", async ({
  page,
}) => {
  await team(page, {
    permissions: ["analytics.view"],
    handler: async (r, path) => {
      if (path === "/summary") {
        await r.fulfill({
          json: {
            is_test: true,
            owners_count: 1,
            bots_count: 1,
            active_bots_count: 1,
            sales_count: 0,
            sales_usd: "0.00",
            owner_income_usd: "0.00",
            platform_income_usd: "0.00",
            pending_payouts: 2,
            queue_depth: 0,
          },
        });
        return true;
      }
      if (path === "/payouts") {
        await r.fulfill({
          json: pageOf([
            {
              id: 1,
              created_at: "2026-11-03T10:00:00Z",
              amount_usd: "10.00",
              status: "unknown",
              is_test: false,
              provider: "crypto_pay",
              original_currency: "USDT",
              original_amount: null,
              valuation_kind: "actual_usd",
              rate_snapshot: {},
            },
            {
              id: 2,
              created_at: "2026-11-03T10:00:00Z",
              amount_usd: "11.00",
              status: "requested",
              is_test: false,
              provider: "crypto_pay",
              original_currency: "USDT",
              original_amount: null,
              valuation_kind: "actual_usd",
              rate_snapshot: {},
            },
          ]),
        });
        return true;
      }
      return false;
    },
  });
  await nav(page).getByRole("button", { name: "Выплаты", exact: true }).click();
  await expect(page.getByText(/Сверяем с провайдером/)).toBeVisible();
  await expect(
    page.getByText("Резерв сохраняется до проверки результата.", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    page.getByText("Сумма в USDT ещё не определена провайдером.", {
      exact: true,
    }),
  ).toHaveCount(2);
  await expect(
    page.getByRole("button", { name: "Одобрить выплату", exact: true }),
  ).not.toBeVisible();
  await expect(
    page.getByRole("button", { name: "Отклонить", exact: true }),
  ).not.toBeVisible();
});

test("owner explicitly switches ledger without merging test and live balances", async ({
  page,
}) => {
  const modes = [];
  await setup(page, {
    routeOverride: async (r, path) => {
      if (path !== "/dashboard") return false;
      const mode = new URL(r.request().url()).searchParams.get("mode");
      modes.push(mode);
      await r.fulfill({
        json: {
          ...dashboard,
          is_test: mode === "test",
          balance: {
            available_usd: mode === "test" ? "72.00" : "20.00",
            reserved_usd: "0.00",
          },
        },
      });
      return true;
    },
  });
  await expect(
    page.getByText("Тестовый баланс", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Сменить учёт", exact: true }).click();
  let dialog = page.getByRole("dialog");
  await dialog
    .getByRole("combobox", { name: "Учёт", exact: true })
    .selectOption("live");
  await dialog.getByRole("button", { name: "Показать", exact: true }).click();
  await expect(
    page.getByText("Доступный баланс", { exact: true }),
  ).toBeVisible();
  await expect(page.locator(".partners-balance > strong")).toContainText(
    "20,00",
  );
  expect(modes.at(-1)).toBe("live");
  await page.getByRole("button", { name: "Сменить учёт", exact: true }).click();
  dialog = page.getByRole("dialog");
  await dialog
    .getByRole("combobox", { name: "Учёт", exact: true })
    .selectOption("test");
  await dialog.getByRole("button", { name: "Показать", exact: true }).click();
  await expect(
    page.getByText("Тестовый баланс", { exact: true }),
  ).toBeVisible();
  await expect(page.locator(".partners-balance > strong")).toContainText(
    "72,00",
  );
  expect(modes.at(-1)).toBe("test");
});

test("live approval requires the immutable server recipient and never sends a client recipient", async ({
  page,
}) => {
  const items = [
    {
      id: 1,
      created_at: "2026-11-03T10:00:00Z",
      amount_usd: "10.00",
      status: "requested",
      is_test: false,
      provider: "crypto_pay",
      original_currency: "USDT",
      original_amount: null,
      valuation_kind: "actual_usd",
      rate_snapshot: {},
      recipient_telegram_id: null,
    },
    {
      id: 2,
      created_at: "2026-11-03T10:00:00Z",
      amount_usd: "20.00",
      status: "requested",
      is_test: false,
      provider: "crypto_pay",
      original_currency: "USDT",
      original_amount: null,
      valuation_kind: "actual_usd",
      rate_snapshot: {},
      recipient_telegram_id: 303,
    },
  ];
  let submitted;
  await team(page, {
    permissions: ["payouts.manage"],
    mode: "live",
    handler: async (r, path) => {
      if (path === "/payouts") {
        await r.fulfill({ json: pageOf(items) });
        return true;
      }
      if (path === "/payouts/2/actions") {
        submitted = r.request().postDataJSON();
        items[1].status = "approved";
        await r.fulfill({ json: items[1] });
        return true;
      }
      return false;
    },
  });
  const rows = page.locator(".partners-admin-record--payouts");
  await expect(
    rows.nth(0).getByText("Получатель не указан", { exact: true }),
  ).toBeVisible();
  await expect(
    rows.nth(0).getByRole("button", { name: "Одобрить выплату", exact: true }),
  ).toBeDisabled();
  await rows
    .nth(1)
    .getByRole("button", { name: "Одобрить выплату", exact: true })
    .click();
  const d = page.getByRole("dialog");
  await expect(
    d.getByText("Telegram ID получателя: 303", { exact: true }),
  ).toBeVisible();
  await d.getByLabel("Причина", { exact: true }).fill("Проверено");
  await d.getByRole("button", { name: "Подтвердить", exact: true }).click();
  await expect(d).not.toBeVisible();
  expect(submitted).toEqual({ action: "approve", reason: "Проверено" });
  await expect(rows.nth(1).getByText(/Одобрена/)).toBeVisible();
});
