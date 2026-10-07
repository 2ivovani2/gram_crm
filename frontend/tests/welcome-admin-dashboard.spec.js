import {test,expect} from "@playwright/test";
test.skip(!process.env.WELCOME_CATALOG_TEST_URL,"Local server required");
test.beforeEach(async({page})=>{await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}))});
function snapshot(product,days=30){const at=new Date().toISOString();const block=data=>({data,collected_at:at,stale:false});return {product,range_days:days,timezone:"Europe/Minsk",blocks:{legacy:block({high_activity_owners:{count:2}}),users:block({total:product==="view"?73:41,new:3,active:5,series:[]}),usage:block({bots:33,channels:40,audience:1043,contacts_ever:524383,contacts_current:520000,bot_subscriptions:1099,audience_owners:12,business:2,totals:product==="view"?[{kind:"channel",status:"completed",value:11,targets:11},{kind:"network",status:"partial",value:2,targets:8}]:[{status:"completed",value:42}],series:[],dialogs:[],tracking_since:at}),finance:block({settled_total:17,paid_count:2,gross_rub:100,refund_rub:10,net_rub:90,series:[]}),advertising:block({totals:[{status:"sent",value:10}],clicks:3,ctr:20,series:[]}),"reliability:24h":block({series:{owner_p95:[{at:Date.now()/1000,value:null}],webhook_p99:[{at:Date.now()/1000,value:.09}]}}),"reliability:7d":block({series:{}})}};}
for(const width of [390,1440])test(`product dashboard numbers, charts, errors and keyboard ${width}`,async({page})=>{
 await page.setViewportSize({width,height:932});let failed=false;
 await page.route("**/api/admin/v1/**",r=>{const u=new URL(r.request().url());if(u.pathname.endsWith("/dashboard"))return failed?r.fulfill({status:503,json:{detail:"Источник недоступен"}}):r.fulfill({json:snapshot(u.searchParams.get("product")||"hello",Number(u.searchParams.get("days")))});return r.fulfill({json:null})});
 await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);
 await expect(page.locator(".pulse-kpi").filter({has:page.getByText("Всего",{exact:true})})).toContainText("41");
 await expect(page.locator(".pulse-contacts")).toContainText("524 383");
 await expect(page.locator(".pulse-links").getByRole("button").filter({hasText:"Активные владельцы"})).toContainText("2");
 await expect(page.locator(".pulse-links").getByRole("button").filter({hasText:"Владельцы с аудиторией"})).toContainText("12");
 await expect(page.locator(".pulse-links").getByRole("button").filter({hasText:"Оплаченные инвойсы"})).toContainText("17");
 await page.locator(".pulse-links button").first().focus();await expect(page.locator(".pulse-links button").first()).toBeFocused();
 await page.screenshot({path:`/private/tmp/gramly-retention-cards-${width}.png`});
 await page.getByRole("button",{name:"Gramly View",exact:true}).click();
 await expect(page.locator(".pulse-kpi").filter({has:page.getByText("Всего",{exact:true})})).toContainText("73");
 await expect(page.getByRole("heading",{name:"Анализы каналов и сеток"})).toBeVisible();
 await expect(page.locator(".pulse-kpi").filter({has:page.getByText("Анализы сеток",{exact:true})})).toContainText("2");
 await page.getByRole("button",{name:"7 дней",exact:true}).first().click();
 await page.locator(".pulse-chart rect").first().focus();
 await expect(page.locator(".pulse-chart-value").first()).not.toContainText("Наведите");
 await page.locator("summary").first().click();await expect(page.locator("table").first()).toBeVisible();
 failed=true;await page.getByRole("button",{name:"Обновить",exact:true}).click();await expect(page.getByRole("alert")).toContainText("Источник недоступен");
 await expect(page.locator(".pulse-kpi").filter({has:page.getByText("Всего",{exact:true})})).toContainText("73");
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.screenshot({path:`/private/tmp/gramly-dashboard-${width}.png`,fullPage:true});
});
test("superseded product response cannot replace newer result",async({page})=>{let release;let hold=false;const gate=new Promise(r=>{release=r});await page.route("**/api/admin/v1/**",async r=>{const u=new URL(r.request().url());const product=u.searchParams.get("product")||"hello";if(hold&&product==="view")await gate;return r.fulfill({json:snapshot(product)});});await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);hold=true;const requested=page.waitForRequest(r=>r.url().includes("/dashboard")&&r.url().includes("product=view"));await page.getByRole("button",{name:"Gramly View",exact:true}).click();await requested;await page.getByRole("button",{name:"Gramly Hello",exact:true}).click();await expect(page.locator(".pulse-kpi").filter({has:page.getByText("Всего",{exact:true})})).toContainText("41");const completed=page.waitForResponse(r=>r.url().includes("/dashboard")&&r.url().includes("product=view"));release();await completed;await expect(page.locator(".pulse-range")).toContainText("Hello");});
