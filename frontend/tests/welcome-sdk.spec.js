import {test,expect} from "@playwright/test";

test.skip(!process.env.WELCOME_CATALOG_TEST_URL,"Local Welcome server required");

test("outside Telegram does not depend on the external SDK",async({page})=>{
  let sdkRequests=0;
  await page.route("https://telegram.org/js/**",route=>{sdkRequests++;return route.abort();});
  await page.route("**/api/v1/public-config",route=>route.fulfill({json:{interface_bot_username:"GramlyHelloBot"}}));
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html`);
  await expect(page.getByRole("heading",{name:"Управление приветствиями живёт внутри Telegram."})).toBeVisible();
  expect(sdkRequests).toBe(0);
});

test("blocked third-party hosts do not block native Telegram readiness or sign-in", async ({page}) => {
  let sessionRequests=0, externalRequests=0;
  await page.addInitScript(()=>{
    window.nativeReadyCalls=0;
    window.TelegramWebviewProxy={postEvent(event){if(event==="web_app_ready")window.nativeReadyCalls++;}};
  });
  for(const host of ["fonts.googleapis.com","fonts.gstatic.com","telegram.org"]){
    await page.route(`https://${host}/**`,route=>{externalRequests++;return route.abort();});
  }
  await page.route("**/api/v1/public-config",r=>r.fulfill({json:{interface_bot_username:"GramlyHelloBot"}}));
  await page.route("**/api/v1/session/telegram",r=>{
    sessionRequests++;
    return r.fulfill({status:401,json:{detail:"Synthetic session rejected"}});
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html#tgWebAppData=synthetic&tgWebAppVersion=8.0&tgWebAppPlatform=ios`,{waitUntil:"commit"});
  await expect(page.getByText("Synthetic session rejected",{exact:true})).toBeVisible({timeout:3000});
  expect(sessionRequests).toBeGreaterThan(0);
  expect(await page.evaluate(()=>window.nativeReadyCalls)).toBeGreaterThan(0);
  expect(externalRequests).toBe(0);
});

test("hung Telegram SDK ends with an actionable error, not endless loading",async({page})=>{
  await page.route("**/telegram-web-app*.js*",()=>{});
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html#tgWebAppVersion=8.0`,{waitUntil:"domcontentloaded"});
  await expect(page.getByRole("heading",{name:"Telegram не отвечает."})).toBeVisible({timeout:12000});
  await expect(page.getByRole("button",{name:"Повторить",exact:true})).toBeVisible();
});

test("failed Telegram SDK is not mistaken for opening outside Telegram",async({page})=>{
  await page.route("**/telegram-web-app*.js*",route=>route.abort());
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html#tgWebAppData=test`,{waitUntil:"domcontentloaded"});
  await expect(page.getByRole("heading",{name:"Telegram не отвечает."})).toBeVisible();
});

test("loaded Telegram SDK reaches server-side session validation",async({page})=>{
  await page.route("**/telegram-web-app*.js*",route=>route.fulfill({contentType:"application/javascript",body:'window.Telegram={WebApp:{initData:"test-only",ready(){},expand(){}}};'}));
  await page.route("**/api/v1/public-config",route=>route.fulfill({json:{interface_bot_username:"GramlyHelloBot"}}));
  let validated=false;
  await page.route("**/api/v1/session/telegram",route=>{validated=true;return route.fulfill({status:401,json:{detail:"Test session rejected"}});});
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html#tgWebAppData=test`,{waitUntil:"domcontentloaded"});
  await expect(page.getByText("Test session rejected",{exact:true})).toBeVisible();
  expect(validated).toBe(true);
});


test("Mini App follows Telegram theme and keeps all five destinations", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await page.addInitScript(() => {
    localStorage.setItem("gramly-hello-theme", "dark");
    window.themeEvents = {};
    window.chromeColors = {};
    window.Telegram = {WebApp:{initData:"synthetic",colorScheme:"light",ready(){},expand(){},
      onEvent(name,handler){window.themeEvents[name]=handler;},offEvent(name){delete window.themeEvents[name];},
      setHeaderColor(color){window.chromeColors.header=color;},setBackgroundColor(color){window.chromeColors.background=color;},setBottomBarColor(color){window.chromeColors.bottom=color;}}};
  });
  await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}));
  await page.route("**/api/v1/**",r=>{
    const path=new URL(r.request().url()).pathname.replace("/api/v1","");
    const data={"/session/telegram":{csrf_token:"synthetic"},"/me":{owner:{first_name:"Тест"},access:{plan_name:"Free"}},"/bots":{bots:[]},"/plans":{plans:[]},"/dashboard":{bots:0,channels:0,contacts:0,delivered:0},"/audience":{items:[],total:0},"/broadcasts":{items:[]}};
    return r.fulfill({json:data[path]||{}});
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html`);
  await expect(page.locator("html")).toHaveAttribute("data-gramly-theme","light");
  const nav=page.getByRole("navigation",{name:"Основные разделы"});
  await expect(nav.getByRole("button")).toHaveCount(5);
  for(const name of ["Приветствие","База","Рассылки","Ещё","Главная"]){
    await nav.getByRole("button",{name,exact:true}).click();
    await expect(nav.getByRole("button",{name,exact:true})).toHaveAttribute("aria-current","page");
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  }
  await page.screenshot({path:"/private/tmp/gramly-miniapp-refresh-light.png",fullPage:true,animations:"disabled"});
  await page.evaluate(()=>{window.Telegram.WebApp.colorScheme="dark";window.themeEvents.themeChanged();});
  await expect(page.locator("html")).toHaveAttribute("data-gramly-theme","dark");
  expect(await page.evaluate(()=>window.chromeColors)).toEqual({header:"#070908",background:"#070908",bottom:"#070908"});
  await page.screenshot({path:"/private/tmp/gramly-miniapp-refresh-dark.png",fullPage:true,animations:"disabled"});
});

test("dashboard timeout and failure leave bot controls available with explicit missing statistics", async ({page}) => {
  await page.addInitScript(()=>{window.Telegram={WebApp:{initData:"synthetic",ready(){},expand(){}}};});
  await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}));
  let dashboardRequests=0;let sessionRequests=0;
  await page.route("**/api/v1/**",r=>{
    const path=new URL(r.request().url()).pathname.replace("/api/v1","");
    if(path==="/session/telegram")sessionRequests++;
    if(path==="/dashboard"){
      dashboardRequests++;
      if(dashboardRequests===1)return;
      if(dashboardRequests===2)return r.fulfill({status:500,json:{detail:"Synthetic dashboard unavailable"}});
      return r.fulfill({json:{bots:1,channels:1,contacts:12,delivered:7}});
    }
    const data={"/session/telegram":{csrf_token:"synthetic"},"/me":{owner:{id:1,first_name:"Тест"},access:{plan_name:"Free"}},"/bots":{bots:[{id:1,username:"testbot",display_name:"Тест",channels:1,contacts:12,webhook_configured:true}]},"/bots/1/flows":{flows:[{id:1,name:"Тестовое приветствие",kind:"welcome",versions:[{id:1,status:"published"}]}]},"/plans":{plans:[]}};
    return r.fulfill({json:data[path]||{}});
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html`);
  const nav=page.getByRole("navigation",{name:"Основные разделы"});
  await expect(nav).toBeVisible({timeout:3000});
  const initialSessionRequests=sessionRequests;
  await expect(page.getByRole("heading",{name:"Приветствие под контролем."})).toBeVisible();
  await expect(page.locator(".workspace-metric-card strong")).toHaveText(["—","—","—","—"]);
  await nav.getByRole("button",{name:"Ещё",exact:true}).click();
  await page.getByRole("button",{name:/Боты и каналы/}).click();
  await expect(page.getByText("@testbot",{exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"Приём заявок",exact:true})).toBeEnabled();
  await nav.getByRole("button",{name:"Главная",exact:true}).click();
  await expect(page.getByRole("alert")).toContainText("Сервер отвечает слишком долго",{timeout:15000});
  await page.getByRole("button",{name:"Повторить статистику",exact:true}).click();
  await expect(page.getByRole("alert")).toContainText("Synthetic dashboard unavailable");
  await expect(page.locator(".workspace-metric-card strong")).toHaveText(["—","—","—","—"]);
  await page.getByRole("button",{name:"Повторить статистику",exact:true}).click();
  await expect(page.locator(".workspace-metric-card .workspace-sr-only")).toHaveText(["7","12","1","1"]);
  await expect(page.locator(".workspace-metric-card strong [aria-hidden=true]")).toHaveText(["7","12","1","1"]);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(sessionRequests).toBe(initialSessionRequests);
});
