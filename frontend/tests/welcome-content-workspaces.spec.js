import { test, expect } from "@playwright/test";
import { ownerSetup, step } from "./welcome-editor-fixtures";
test.skip(
  !process.env.WELCOME_CATALOG_TEST_URL,
  "Local Welcome server required",
);

const snapshot = (text) => ({
  name: "Приветствие",
  kind: "welcome",
  version_id: 1,
  first_delay_seconds: 0,
  button_style: null,
  steps: [
    {
      payload: { type: "text", text },
      delay_after_seconds: 0,
      attachments: [],
      keyboard: null,
    },
  ],
});
const packageData = {
  package_hash: "a".repeat(64),
  live_hash: "b".repeat(64),
  package_revision: 3,
  flows: [
    {
      id: 1,
      name: "Приветствие",
      kind: "welcome",
      removed: false,
      before: snapshot("Исходное сообщение"),
      current: snapshot("Опубликованное сообщение"),
      proposed: snapshot("Подготовленное сообщение"),
    },
  ],
};
const baseRequest = () => ({
  id: 9,
  role: "owner",
  status: "awaiting_owner",
  status_label: "Ждёт принятия клиентом",
  revision: 4,
  package_revision: 3,
  delegate_username: "delegate_test",
  note: "Подготовьте приветствие для нашего сообщества",
  payload_purged: false,
  bot_names: ["Первый бот", "Второй бот"],
  bots: [
    {
      id: 8,
      name: "Первый бот",
      channels: [{ id: 10, title: "Тестовый канал" }],
    },
    { id: 12, name: "Второй бот", channels: [] },
  ],
  flows: [
    {
      id: 1,
      flow_id: 1000,
      bot_id: 8,
      name: "Приветствие",
      kind: "welcome",
      removed: false,
      scenario: {},
    },
  ],
  history: [
    {
      id: 10,
      kind: "submit",
      comment: "Готово, проверьте сообщения",
      created_at: "2026-10-26T10:00:00Z",
      author: "delegate",
      context: {},
    },
  ],
});
const doc = (kind = "welcome") => ({
  flow: {
    id: 1000,
    name: "Приветствие",
    kind,
    bot_id: 8,
    bot_username: "gramly_test",
    channel_ids: [],
    max_steps: 5,
    max_files: 5,
  },
  version: {
    id: 1010,
    edit_revision: 1,
    first_delay_seconds: 0,
    button_style: null,
  },
  steps: [step()],
  channels: [],
});
async function enter(page, title) {
  await page.getByRole("button", { name: "Закрыть", exact: true }).click();
  await page
    .getByRole("navigation", { name: "Основные разделы" })
    .getByRole("button", { name: "Ещё", exact: true })
    .click();
  await page.getByRole("button", { name: new RegExp(title) }).click();
}
async function setupRequests(
  page,
  {
    role = "owner",
    status = "awaiting_owner",
    failAccept = false,
    theme = "light",
  } = {},
) {
  await ownerSetup(page, { theme });
  let item = baseRequest();
  item.role = role;
  item.status = status;
  if (status === "in_work") item.status_label = "В работе";
  const calls = [];
  await page.route("**/api/v1/setup/**", async (route) => {
    const request = route.request(),
      path = new URL(request.url()).pathname.replace("/api/v1", "");
    let body = {};
    if (path === "/setup/requests")
      body = { enabled: true, requests: [item], has_more: false };
    else if (path === "/setup/requests/9") body = item;
    else if (path.endsWith("/comparison")) body = packageData;
    else if (path.includes("/editor/")) body = doc();
    else if (path.includes("/drafts/")) {
      calls.push({ path, data: request.postDataJSON() });
      body = {
        ...doc(),
        version: { ...doc().version, edit_revision: 2 },
        steps: request.postDataJSON().steps,
      };
    } else if (path.includes("/actions/")) {
      const name = path.split("/").at(-1);
      calls.push({
        name,
        data: request.postDataJSON(),
        key: request.headers()["idempotency-key"],
      });
      if (name === "accept" && failAccept)
        return route.fulfill({
          status: 409,
          json: {
            detail:
              "Содержимое изменилось после сравнения. Просмотрите и примите новую версию",
          },
        });
      if (name === "review") body = { ...item, comparison: packageData };
      else {
        if (name === "accept") {
          item = {
            ...item,
            status: "published",
            status_label: "Опубликовано",
            revision: 5,
          };
        }
        if (name === "cancel") {
          item = {
            ...item,
            status: "cancelled_by_owner",
            status_label: "Отменена клиентом",
            revision: 5,
          };
        }
        body = item;
      }
    }
    return route.fulfill({ json: body });
  });
  await enter(page, "Настройка приветок");
  if (role === "delegate")
    await page
      .getByRole("button", { name: "Заявки для меня", exact: true })
      .click();
  await page.getByRole("button", { name: /ЗАЯВКА #9/ }).click();
  await expect(
    page.getByRole("heading", { name: item.status_label, exact: true }),
  ).toBeVisible();
  return { calls };
}

test("scenario form validates minimum idle and creates a disabled trigger", async ({
  page,
}) => {
  await ownerSetup(page);
  const calls = [];
  let scenarios = [];
  await page.route("**/api/v1/bots/8/scenarios", async (route) => {
    if (route.request().method() === "POST") {
      calls.push(route.request().postDataJSON());
      scenarios = [
        {
          ...calls[0],
          enabled: false,
          id: 40,
          flow_id: 1000,
          bot_id: 8,
          revision: 1,
          availability_error: "",
        },
      ];
      return route.fulfill({ json: scenarios[0] });
    }
    return route.fulfill({
      json: {
        enabled: true,
        scenarios,
        channels: [{ id: 10, title: "Тестовый канал" }],
      },
    });
  });
  await enter(page, "Сценарии");
  await page
    .getByRole("button", { name: "Создать сценарий", exact: true })
    .click();
  await page
    .getByLabel("Название сценария", { exact: true })
    .fill("Напомнить о нас");
  await page.getByLabel("Часы", { exact: true }).fill("0");
  await page
    .getByRole("button", { name: "Сохранить настройки", exact: true })
    .click();
  await expect(page.getByRole("alert")).toContainText("от 1 минуты");
  expect(calls).toHaveLength(0);
  await page.getByLabel("Минуты", { exact: true }).fill("1");
  await page
    .getByRole("button", { name: "Сохранить настройки", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Напомнить о нас", exact: true }),
  ).toBeVisible();
  expect(calls[0]).toMatchObject({
    idle_seconds: 60,
    trigger: "idle",
    repeat: true,
    continue_after_subscription: false,
  });
});

test("scenario can publish bot-wide without a channel picker", async ({
  page,
}) => {
  await ownerSetup(page);
  const scenario = {
    id: 40,
    flow_id: 1000,
    bot_id: 8,
    revision: 1,
    availability_error: "",
    name: "Ответ на текст",
    trigger: "text",
    enabled: false,
    channel_id: null,
    idle_seconds: 3600,
    repeat: true,
    continue_after_subscription: false,
  };
  await page.route("**/api/v1/bots/8/scenarios", (route) =>
    route.fulfill({
      json: { enabled: true, scenarios: [scenario], channels: [] },
    }),
  );
  await page.route("**/api/v1/editor/flows/1000", (route) =>
    route.fulfill({ json: doc("scenario") }),
  );
  let launched = false;
  await page.route("**/api/v1/editor/drafts/1010/launch", (route) => {
    launched = true;
    return route.fulfill({ json: { status: "published" } });
  });
  await enter(page, "Сценарии");
  await page.getByRole("button", { name: "Сообщения", exact: true }).click();
  await page
    .getByRole("button", { name: "Далее: предпросмотр", exact: true })
    .click();
  await expect(
    page.getByText("Каналы для этой цепочки", { exact: true }),
  ).toHaveCount(0);
  await page
    .getByRole("button", {
      name: "Опубликовать и включить сценарий",
      exact: true,
    })
    .click();
  await expect(page.getByText(/по новым событиям/)).toBeVisible();
  expect(launched).toBe(true);
});

test("owner must compare the whole package before atomic acceptance", async ({
  page,
}) => {
  const { calls } = await setupRequests(page);
  await expect(
    page.getByRole("button", { name: "Принять и опубликовать", exact: true }),
  ).toBeDisabled();
  await page
    .getByRole("button", { name: "Проверить весь пакет", exact: true })
    .click();
  await expect(
    page.getByText("Опубликованное сообщение", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Подготовленное сообщение", { exact: true }),
  ).toBeVisible();
  await page.getByLabel("Комментарий к заявке или решению").fill("Всё верно");
  await page
    .getByRole("button", { name: "Принять и опубликовать", exact: true })
    .click();
  await expect(
    page.getByRole("dialog", { name: "Опубликовать весь проверенный пакет?" }),
  ).toContainText("Первый бот, Второй бот");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Принять и опубликовать", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Опубликовано", exact: true }),
  ).toBeVisible();
  expect(calls.find((c) => c.name === "accept").data).toMatchObject({
    expected_revision: 4,
    review_hash: "a".repeat(64),
    comment: "Всё верно",
  });
});

test("stale acceptance keeps comparison and does not claim success", async ({
  page,
}) => {
  await setupRequests(page, { failAccept: true });
  await page
    .getByRole("button", { name: "Проверить весь пакет", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Принять и опубликовать", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Принять и опубликовать", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toContainText(
    "Содержимое изменилось после сравнения",
  );
  await expect(
    page.getByRole("heading", { name: "Ждёт принятия клиентом", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Продолжить редактирование", exact: true })
    .click();
  await expect(
    page.getByText("Подготовленное сообщение", { exact: true }),
  ).toBeVisible();
});

test("delegate saves only isolated request draft and has no publish action", async ({
  page,
}) => {
  const { calls } = await setupRequests(page, {
    role: "delegate",
    status: "in_work",
  });
  await expect(
    page.getByRole("button", { name: "Принять и опубликовать", exact: true }),
  ).toHaveCount(0);
  await page
    .getByRole("button", { name: "Редактировать сообщения", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Текст сообщения", exact: true })
    .fill("От настройщика");
  await page
    .getByRole("button", { name: "Сохранить черновик", exact: true })
    .click();
  expect(calls.find((c) => c.path?.includes("/drafts/")).path).toBe(
    "/setup/requests/9/drafts/1010",
  );
  await page
    .getByRole("button", { name: "Далее: предпросмотр", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: /Запустить|Опубликовать и включить/ }),
  ).toHaveCount(0);
  await page
    .getByRole("button", { name: "Готово: к заявке", exact: true })
    .click();
  await expect(
    page.getByRole("button", {
      name: "Отправить владельцу на проверку",
      exact: true,
    }),
  ).toBeVisible();
});

for (const theme of ["light", "dark"])
  test(`request timeline and comparison stay readable at 390px ${theme}`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await setupRequests(page, { theme });
    await page.getByRole("button", { name: "История", exact: true }).click();
    await expect(
      page.getByText("Готово, проверьте сообщения", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".request-history time")).toBeVisible();
    await page
      .getByRole("button", { name: "Сравнение изменений", exact: true })
      .click();
    await expect(
      page.getByText("Подготовленное сообщение", { exact: true }),
    ).toBeVisible();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    ).toBe(true);
    await page.screenshot({
      path: `output/taskboard-${theme}-comparison-390.png`,
      fullPage: true,
    });
  });

test("request creation requires explicit review and permits an empty note", async ({
  page,
}) => {
  await ownerSetup(page);
  let created = null;
  await page.route("**/api/v1/setup/requests", (route) => {
    if (route.request().method() === "POST") {
      created = route.request().postDataJSON();
      return route.fulfill({
        json: {
          ...baseRequest(),
          status: "sent",
          status_label: "Отправлена",
          invite_token: "safe-local-test-token",
        },
      });
    }
    return route.fulfill({
      json: { enabled: true, requests: [], has_more: false },
    });
  });
  await enter(page, "Настройка приветок");
  await page
    .getByRole("button", { name: "Создать заявку", exact: true })
    .click();
  await page
    .locator(".feature-bot-choices input[type=checkbox]")
    .first()
    .check();
  await page
    .getByLabel("Telegram username настройщика", { exact: true })
    .fill("@abcd");
  await page
    .getByRole("button", { name: "Проверить заявку", exact: true })
    .click();
  expect(created).toBeNull();
  await expect(
    page.getByRole("heading", {
      name: "Проверьте перед отправкой",
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Отправить заявку", exact: true })
    .click();
  await expect(
    page.getByLabel("Ссылка приглашения", { exact: true }),
  ).toHaveValue(/start=setup_safe-local-test-token/);
  expect(created).toMatchObject({ bot_ids: [8], username: "@abcd", note: "" });
});

test("scenario validation keeps an unnamed draft instead of sending it", async ({
  page,
}) => {
  await ownerSetup(page);
  let writes = 0;
  await page.route("**/api/v1/bots/8/scenarios", (route) => {
    if (route.request().method() !== "GET") writes++;
    return route.fulfill({
      json: { enabled: true, scenarios: [], channels: [] },
    });
  });
  await enter(page, "Сценарии");
  await page
    .getByRole("button", { name: "Создать сценарий", exact: true })
    .click();
  await page.getByLabel("Название сценария", { exact: true }).fill("");
  await page
    .getByRole("button", { name: "Сохранить настройки", exact: true })
    .click();
  await expect(page.getByRole("alert")).toContainText("Укажите название");
  expect(writes).toBe(0);
});


for (const theme of ["light", "dark"]) {
  test(`four scenario recipes use real data and live form preview in ${theme}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await ownerSetup(page, { theme });
    const types = ["idle", "join_request", "joined", "text"];
    const scenarios = types.map((trigger, index) => ({
      id: 40 + index, flow_id: 1000 + index, bot_id: 8, revision: 1,
      name: `Цепочка ${index + 1}`, trigger, channel_id: trigger === "joined" || trigger === "join_request" ? 10 : null,
      idle_seconds: 3600, repeat: true, continue_after_subscription: false, enabled: true, availability_error: "",
    }));
    await page.route("**/api/v1/bots/8/scenarios", route => route.fulfill({ json: {
      enabled: true, scenarios, channels: [{ id: 10, title: "Наш канал с длинным названием" }],
    }}));
    await enter(page, "Сценарии");
    const cards = page.locator(".scenario-card");
    await expect(cards).toHaveCount(4);
    for (let index = 0; index < 4; index++) {
      await expect(cards.nth(index).locator(".scenario-recipe")).toContainText(`Цепочка ${index + 1}`);
      await expect(cards.nth(index).locator(".scenario-recipe")).toContainText("Когда");
      await expect(cards.nth(index).locator(".scenario-recipe")).toContainText("Тогда");
    }
    await expect(cards.nth(1)).toContainText("Наш канал с длинным названием");
    await expect(cards.nth(2)).toContainText("Наш канал с длинным названием");
    await cards.nth(0).getByRole("button", { name: "Настройки", exact: true }).click();
    await page.getByLabel("Название сценария", { exact: true }).fill("Вечернее знакомство");
    const preview = page.locator("form .scenario-recipe");
    await expect(preview).toContainText("Вечернее знакомство");
    for (const type of types) {
      await page.getByRole("combobox", { name: "Событие запуска", exact: true }).selectOption(type);
      if (type === "joined" || type === "join_request")
        await page.getByRole("combobox", { name: /^Канал события/ }).selectOption("10");
      await expect(preview).toContainText(type === "text" ? "Новое личное текстовое сообщение" : type === "idle" ? "Через" : "Наш канал с длинным названием");
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  });
}
