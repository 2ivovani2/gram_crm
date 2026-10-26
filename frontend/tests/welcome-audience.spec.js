import { test, expect } from "@playwright/test";

test.skip(!process.env.WELCOME_CATALOG_TEST_URL, "Local Welcome server required");

async function setup(page, audienceHandler) {
  await page.route("https://fonts.googleapis.com/**", route => route.fulfill({body:"", contentType:"text/css"}));
  await page.route("https://telegram.org/**", route => route.fulfill({body:"", contentType:"application/javascript"}));
  await page.addInitScript(() => {
    window.Telegram = {WebApp:{initData:"synthetic-audience-test",ready(){},expand(){}}};
  });
  const requests = [];
  await page.route("**/api/v1/**", async route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/v1", "");
    let body = {};
    if (path === "/session/telegram") body = {csrf_token:"test"};
    else if (path === "/me") body = {owner:{first_name:"Test"},access:{plan_name:"Business"}};
    else if (path === "/bots") body = {bots:[
      {id:8,username:"first_bot",display_name:"First"},
      {id:9,username:"second_bot",display_name:"Second"},
    ]};
    else if (path === "/bots/8" || path === "/bots/9") body = {channels:[{id:30,title:"Test channel"}]};
    else if (path === "/plans") body = {plans:[]};
    else if (path.endsWith("/flows")) body = {flows:[]};
    else if (path === "/broadcasts") body = {items:[]};
    else if (path === "/audience") {
      requests.push(url);
      return audienceHandler(route, url);
    }
    await route.fulfill({json:body});
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html?bot_id=8`);
  await page.getByRole("button",{name:"Рассылки",exact:true}).first().click();
  await page.getByRole("button",{name:"Создать",exact:true}).click();
  return requests;
}

test("audience failure is distinct from zero and can be retried", async ({page}) => {
  let fail = true;
  await setup(page, route => route.fulfill(fail
    ? {status:503,json:{detail:"Audience temporarily unavailable"}}
    : {json:{items:[],total:11}}));
  await expect(page.getByRole("alert")).toContainText("Audience temporarily unavailable");
  await expect(page.getByText("0 получателей",{exact:true})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"Получатели не загружены"})).toBeDisabled();
  fail = false;
  await page.getByRole("button",{name:"Повторить загрузку"}).click();
  await expect(page.getByText("11 получателей",{exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"Запустить для 11"})).toBeEnabled();
});

test("real empty audience displays zero without a network error", async ({page}) => {
  await setup(page, route => route.fulfill({json:{items:[],total:0}}));
  await expect(page.getByText("0 получателей",{exact:true})).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByRole("button",{name:"Запустить для 0"})).toBeDisabled();
});

test("switching bots clears the old channel and ignores delayed counts", async ({page}) => {
  let release;
  const delayed = new Promise(resolve => {release=resolve;});
  const requests = await setup(page, async (route,url) => {
    if(url.searchParams.get("bot_id")==="8" && url.searchParams.get("source_channel_id")) {
      await delayed;
      return route.fulfill({json:{items:[],total:99}}).catch(()=>{});
    }
    return route.fulfill({json:{items:[],total:url.searchParams.get("bot_id")==="9"?3:11}});
  });
  await expect(page.getByText("11 получателей",{exact:true})).toBeVisible();
  await page.locator(".broadcast-target").getByLabel("Источник").selectOption("30");
  await expect(page.getByText("Загружаем получателей…",{exact:true})).toBeVisible();
  await page.locator(".broadcast-target").getByLabel("Бот").selectOption("9");
  await expect(page.getByText("3 получателей",{exact:true})).toBeVisible();
  release();
  await expect(page.getByText("99 получателей",{exact:true})).toHaveCount(0);
  await expect(page.locator(".broadcast-target").getByLabel("Источник")).toHaveValue("");
  expect(requests.filter(url=>url.searchParams.get("bot_id")==="9")
    .every(url=>!url.searchParams.has("source_channel_id"))).toBe(true);
});

test("broadcast confirmation preserves focus and retries the same draft after launch failure", async ({page}) => {
  await setup(page, route => route.fulfill({json:{items:[],total:11}}));
  const creates = [], launches = [];
  await page.route("**/api/v1/broadcasts", route => {
    if(route.request().method() !== "POST") return route.fallback();
    creates.push(route.request().postDataJSON());
    return route.fulfill({json:{id:73}});
  });
  await page.route("**/api/v1/broadcasts/*/launch", route => {
    launches.push(new URL(route.request().url()).pathname);
    return route.fulfill(launches.length === 1
      ? {status:503,json:{detail:"Launch temporarily unavailable"}}
      : {json:{id:73,status:"scheduled",recipients:11}});
  });
  await page.getByRole("textbox",{name:"Текст сообщения",exact:true}).fill("Привет, сообщество!");
  const trigger = page.getByRole("button",{name:"Запустить для 11",exact:true});
  const dialog = page.getByRole("dialog",{name:"Запустить рассылку?",exact:true});
  const cancel = dialog.getByRole("button",{name:"Продолжить редактирование",exact:true});
  const confirm = dialog.getByRole("button",{name:"Запустить рассылку",exact:true});
  await trigger.click();
  await expect(dialog).toBeVisible();
  await expect(cancel).toBeFocused();
  expect(creates).toHaveLength(0);
  expect(launches).toHaveLength(0);
  await page.keyboard.press("Tab");
  await expect(confirm).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(trigger).toBeFocused();
  await trigger.click();
  await cancel.click();
  await expect(trigger).toBeFocused();
  expect(creates).toHaveLength(0);
  expect(launches).toHaveLength(0);
  await trigger.click();
  await confirm.click();
  await expect(dialog.getByRole("alert")).toContainText("Launch temporarily unavailable");
  await expect(dialog).toBeVisible();
  expect(creates).toHaveLength(1);
  expect(launches).toEqual(["/api/v1/broadcasts/73/launch"]);
  await confirm.click();
  await expect(page.getByRole("heading",{name:"Рассылки",exact:true})).toBeVisible();
  await expect(dialog).toHaveCount(0);
  expect(creates).toHaveLength(1);
  expect(creates[0]).toMatchObject({bot_id:8,source_channel_id:null,content:{payload:{text:"Привет, сообщество!"}}});
  expect(launches).toEqual(["/api/v1/broadcasts/73/launch","/api/v1/broadcasts/73/launch"]);
});
