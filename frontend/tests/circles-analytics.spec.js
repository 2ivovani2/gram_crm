import {test,expect} from "@playwright/test";
const origin=process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin,"Local Welcome server required");
const now=new Date().toISOString();
const catalogue={authors:{total:4,active:3,inactive:1},clips:{total:11,active:7,inactive:4,draft:1,archived:2,hidden_author:1},categories:3};
const reactions={likes:9,dislikes:2,rated_clips:3,clips:[{id:7,title:"Кружок для проверки",author:"Тестовая анкета",likes:9,dislikes:2}]};
const snapshot=(section)=>({status:"ready",collected_at:now,source_at:now,coverage:{state:"complete",financial_state:"complete",
  tracking_since:"2026-01-01T00:00:00Z",period_complete:true,comparison_complete:true,holes:[]},data:section==="overview"?{catalogue,new:120,active:210,first_delivery:90,trial_views:180,
    first_payers:24,repeat_payers:6,usd_cents:7500,stars:700,manual_grants:2,manual_views:30,
    previous:{new:100,active:180},retention:{d1:{numerator:50,denominator:100,percent:50}},
    series:[{date:"2026-11-19",delivery:50,trial:20},{date:"2026-11-20",delivery:70,trial:30}]}:
  section==="activation"?{activation:[{key:"new",users:100},{key:"delivery",users:70},{key:"trial_exhausted",users:50}],
    trial_conversion:[{hours:24,cohort:100,funnel:[{key:"new",users:100},{key:"trial_delivery",users:70},{key:"trial_offer",users:65},{key:"trial_cta",users:30},{key:"invoice",users:25},{key:"paid",users:20}],revenue_per_new:{rub_cents:"150",usd_cents:"10",stars:"2"},refunded_orders:1,blocked_users:2}],
    checkout:[{key:"shop",users:50},{key:"method",users:40},{key:"invoice",users:30},{key:"paid",users:20}],method_shown:{stars:30,crypto:20,sbp:10},by_provider:[],by_product:[]}:
  section==="content"?{catalogue,reactions,cohorts:[{date:"2026-11-10",users:10,d1:{numerator:5,denominator:10,percent:50},d7:null,d30:null}],
    totals:{spin:4,random_confirm:8,random_delivery:4,empty:2},clips:[{id:7,delivery:8,open:4,like:2}],authors:[],categories:[],random_users:3,repeat_random_users:1}:
    {values:{callback_p95:0.3,callback_samples:50,video_p95:2,video_samples:2,responses:52,errors:0,cache_hits:20,queue_age:0}}});

async function setup(page,{failure=false,partial=false,conversion=null,permissions=["analytics.view","content.view","content.edit","pricing.manage"]}={}) {
  await page.emulateMedia({reducedMotion:"reduce"});
  const reads=[];
  let failed=failure;
  await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}));
  await page.route("**/api/admin/v1/**",async route=>{
    const url=new URL(route.request().url());
    const path=url.pathname.replace("/api/admin/v1/partners","");
    if(path==="/session")return route.fulfill({json:{username:"operator",permissions,is_super_admin:false,ledger_mode:"live",circles_enabled:true}});
    if(path.startsWith("/circles/analytics/")){
      reads.push(url.search);
      if(failed)return route.fulfill({status:503,json:{detail:"Снимок временно недоступен"}});
      const data=snapshot(path.split("/").at(-1));
      if(conversion&&data.data)data.data.conversion_v2=conversion;
      if(partial)data.coverage={state:"partial",financial_state:"partial",tracking_since:now,holes:[{since:now,until:now}]};
      return route.fulfill({json:data});
    }
    if(path==="/circles/categories")return route.fulfill({json:{items:[{id:"female",name:"Женская"}]}});
    return route.fulfill({json:{items:[],page:1,has_more:false}});
  });
  return {reads,recover:()=>{failed=false;}};
}

for(const width of [390,430,1440])test(`analytics filters, truthful metrics and layout ${width}`,async({page})=>{
  await page.setViewportSize({width,height:1000});
  const {reads}=await setup(page);
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}`);
  await expect(page.getByRole("heading",{name:"От первого кружка до возвращения"})).toBeVisible();
  await expect(page.getByText("Покрытие периода подтверждено")).toBeVisible();
  await expect(page.getByText("120",{exact:true})).toBeVisible();
  const inventory=page.locator(".studio-panel").filter({has:page.getByRole("heading",{name:"Каталог сейчас",exact:true})});
  await expect(inventory.locator(".studio-metric").filter({hasText:"Всего кружков"}).locator("strong")).toHaveText("11");
  await expect(inventory.getByText("Активные: 7 · Неактивные: 4",{exact:true})).toBeVisible();
  await expect(inventory.getByText("Активные: 3 · Неактивные: 1",{exact:true})).toBeVisible();
  await page.screenshot({path:`output/circles-catalogue-metrics-20261120/overview-${width}.png`,fullPage:true});
  await page.getByRole("radiogroup",{name:"Период аналитики"}).getByRole("radio",{name:"7 дней"}).focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("radio",{name:"30 дней"})).toBeFocused();
  await expect(page).toHaveURL(/circles_period=30/);
  const tabs=page.getByRole("group",{name:"Экран аналитики"});
  await tabs.getByRole("button",{name:"Активация и оплата",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Первые 24 часа",exact:true})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Пробный кружок → покупка · 24 часа",exact:true})).toBeVisible();
  await expect(page.getByText("Нажали «Все кружки автора»",{exact:true})).toBeVisible();
  await page.screenshot({path:`output/circles-single-trial-20261127/activation-${width}.png`,fullPage:true});
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await tabs.getByRole("button",{name:"Удержание и контент",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Возвращаемость по когортам"})).toBeVisible();
  const ratings=page.locator(".studio-panel").filter({has:page.getByRole("heading",{name:"Оценки кружков сейчас",exact:true})});
  await expect(ratings.locator(".studio-metric").filter({has:page.getByText("Лайки",{exact:true})}).locator("strong")).toHaveText("9");
  await expect(ratings.getByRole("cell",{name:"Тестовая анкета",exact:true})).toBeVisible();
  await expect(page.getByRole("columnheader",{name:"Нажатия 👍",exact:true}).first()).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:`output/circles-catalogue-metrics-20261120/content-${width}.png`,fullPage:true});
  await tabs.getByRole("button",{name:"Качество работы",exact:true}).click();
  const video=page.locator(".studio-metric").filter({hasText:"Видео · p95"});
  await expect(video.locator("strong")).toHaveText("—");
  await expect(page.locator(".studio-metric").filter({hasText:"Кнопки · p95"}).locator("strong")).toHaveText("300 мс");
  await page.getByRole("combobox",{name:"Учёт",exact:true}).selectOption("true");
  await expect.poll(()=>reads.at(-1)).toContain("is_test=true");
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:`output/circles-catalogue-metrics-20261120/analytics-${width}.png`,fullPage:true});
});

test("snapshot failures retry in place and partial coverage hides conversion claims",async({page})=>{
  const {recover}=await setup(page,{failure:true,partial:true});
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}&circles_analytics=activation`);
  await expect(page.getByText("Снимок временно недоступен")).toBeVisible();
  recover();
  await page.getByRole("button",{name:"Повторить загрузку",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Первые 24 часа",exact:true})).toBeVisible();
  await expect(page.getByText("В периоде есть пропуски; конверсии не подтверждены.",{exact:false})).toBeVisible();
  await expect(page.getByText("Конверсия пока не подтверждена").first()).toBeVisible();
  await expect(page.getByText(/% от первой ступени/)).toHaveCount(0);
});

test("analytics permission gates navigation without requesting snapshots",async({page})=>{
  const {reads}=await setup(page,{permissions:["content.view"]});
  await page.goto(`${origin}/admin.html?section=GramlyPartners`);
  await expect(page.getByRole("navigation",{name:"Разделы магазина"})).toBeVisible();
  await expect(page.getByRole("navigation",{name:"Разделы магазина"}).getByRole("button",{name:"Аналитика",exact:true})).toHaveCount(0);
  expect(reads).toHaveLength(0);
});

test("background tabs do not poll snapshots",async({page})=>{
  await page.clock.install();
  const {reads}=await setup(page);
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}`);
  await expect(page.getByText("Покрытие периода подтверждено")).toBeVisible();
  await page.evaluate(()=>Object.defineProperty(document,"hidden",{configurable:true,get:()=>true}));
  const before=reads.length;
  await page.clock.fastForward(900001);
  expect(reads).toHaveLength(before);
  await page.evaluate(()=>{Object.defineProperty(document,"hidden",{configurable:true,get:()=>false});document.dispatchEvent(new Event("visibilitychange"));});
  await expect.poll(()=>reads.length).toBe(before+1);
});

test("missing first snapshot is unknown and never a zero-filled dashboard",async({page})=>{
  await setup(page);
  await page.route("**/api/admin/v1/partners/circles/analytics/**",route=>route.fulfill({json:{status:"unknown",data:null,collected_at:null,coverage:{state:"unknown"}}}));
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}`);
  await expect(page.getByText("Сбор работает отдельно от бота. Здесь появится первый готовый снимок.")).toBeVisible();
  await expect(page.locator(".circles-kpi-grid .studio-metric")).toHaveCount(0);
  await expect(page.getByText("Покрытие периода подтверждено")).toHaveCount(0);
});

for (const width of [390,430,1440]) test(`gateway financial report keeps currencies and URL filters ${width}`,async({page})=>{
  await page.setViewportSize({width,height:1000});
  await setup(page);
  await page.route("**/api/admin/v1/partners/circles/analytics/activation?**",route=>{
    const data=snapshot("activation");
    data.data.payment_breakdown=[
      {provider:"cispay",method:"sbp",attempts:4,invoices:3,paid:2,refunded:1,failed:1,review:0,conversion:null,
        confirmation_p50_seconds:null,confirmation_p95_seconds:null,confirmation_samples:2,
        money:[{currency:"RUB",nominal:10000,customer_fee:600,merchant:10000}]},
      {provider:"bigpay",method:"stripe",attempts:2,invoices:2,paid:2,refunded:0,failed:0,review:0,conversion:100,
        confirmation_p50_seconds:null,confirmation_p95_seconds:null,confirmation_samples:2,
        money:[{currency:"USD",nominal:500,customer_fee:null,merchant:null}]},
    ];
    return route.fulfill({json:data});
  });
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}&circles_analytics=activation`);
  const report=page.locator(".studio-panel").filter({has:page.getByRole("heading",{name:"Платежи по кассам и способам",exact:true})});
  await expect(report.getByText("100 RUB",{exact:true}).first()).toBeVisible();
  await expect(report.getByText("6 RUB",{exact:true})).toBeVisible();
  await expect(report.getByText("5 USD",{exact:true})).toBeVisible();
  await report.getByRole("combobox",{name:"Касса",exact:true}).selectOption("bigpay");
  await expect(page).toHaveURL(/circles_pay_provider=bigpay/);
  await expect(report.getByText("100 RUB",{exact:true})).toHaveCount(0);
  await report.getByRole("combobox",{name:"Способ оплаты",exact:true}).selectOption("stripe");
  await expect(page).toHaveURL(/circles_pay_method=stripe/);
  await page.reload();
  await expect(report.getByRole("combobox",{name:"Касса",exact:true})).toHaveValue("bigpay");
  await expect(report.getByRole("combobox",{name:"Способ оплаты",exact:true})).toHaveValue("stripe");
  await expect(report.getByText("5 USD",{exact:true})).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:`output/payment-gateways-20261125/report-${width}.png`,fullPage:true});
});

test("previous-period comparison requires its own complete coverage",async({page})=>{
  await setup(page);
  await page.route("**/api/admin/v1/partners/circles/analytics/**",route=>{
    const data=snapshot("overview");
    data.coverage.comparison_complete=false;
    return route.fulfill({json:data});
  });
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}`);
  await expect(page.getByText("Покрытие периода подтверждено")).toBeVisible();
  await expect(page.getByText("Сравнение появится после покрытия обоих периодов")).toHaveCount(2);
  await expect(page.getByText(/Предыдущий период:/)).toHaveCount(0);
});


test("unavailable catalogue and current ratings remain unknown",async({page})=>{
  await setup(page);
  await page.route("**/api/admin/v1/partners/circles/analytics/**",route=>{
    const section=new URL(route.request().url()).pathname.split("/").at(-1);
    const data=snapshot(section);data.data.catalogue=null;data.data.reactions=null;
    return route.fulfill({json:data});
  });
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}`);
  const inventory=page.locator(".studio-panel").filter({has:page.getByRole("heading",{name:"Каталог сейчас",exact:true})});
  await expect(inventory.locator(".studio-metric strong")).toHaveText(["—","—","—"]);
  await page.getByRole("group",{name:"Экран аналитики"}).getByRole("button",{name:"Удержание и контент",exact:true}).click();
  await expect(page.getByText("Текущие оценки пока неизвестны. Нужен готовый снимок.")).toBeVisible();
  await expect(page.getByText("Оценок пока нет.",{exact:true})).toHaveCount(0);
});


for(const width of [390,430,1440])test(`conversion v2 independent purchase paths ${width}`,async({page})=>{
  await page.setViewportSize({width,height:1000});
  const cohort={hours:24,cohort:10,immature:20,purchase_conversion:{numerator:3,denominator:10,percent:30},
    repeat_purchase_conversion:{numerator:0,denominator:10,percent:0},
    stages:[{key:"trial_views_cta",users:5},{key:"trial_cta",users:0},{key:"paid",users:3}],
    revenue_per_new:{rub_cents:"150",usd_cents:"0",stars:"2"},refunded_orders:0};
  await setup(page,{conversion:{version:2,tracking_since:now,cohorts:[cohort,{...cohort,hours:168,cohort:0,immature:30}]}});
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}&circles_analytics=activation`);
  const panel=page.locator(".studio-panel").filter({has:page.getByRole("heading",{name:"Новый путь покупки · версия 2",exact:true})});
  await expect(panel.getByText("30%",{exact:true})).toBeVisible();
  await expect(panel.getByText("Нажали «Выбрать просмотры»",{exact:true})).toBeVisible();
  await expect(panel.getByText("Когорта ещё не созрела; результат неизвестен.")).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:`output/circles-conversion-20261130/analytics-${width}.png`,fullPage:true});
});

test("conversion v2 missing cohort does not show a false zero",async({page})=>{
  await setup(page,{conversion:{version:2,tracking_since:null,cohorts:[]}});
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent("Аналитика")}&circles_analytics=activation`);
  await expect(page.getByText("Новая когорта ещё не накоплена. Конверсия пока неизвестна.")).toBeVisible();
});
