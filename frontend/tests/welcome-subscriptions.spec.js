import {test,expect} from "@playwright/test";
test.skip(!process.env.WELCOME_CATALOG_TEST_URL,"Local Welcome server required");
for(const width of [390,1440])test(`subscription periods, manual renewal, cancel and retry ${width}`,async({page})=>{
 await page.setViewportSize({width,height:932});let canceled=false,fail=true;const writes=[];
 await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}));
 await page.route("https://telegram.org/**",r=>r.fulfill({contentType:"application/javascript",body:""}));
 await page.addInitScript(()=>{window.Telegram={WebApp:{initData:"synthetic",ready(){},expand(){},openTelegramLink(){},openInvoice(){}}}});
 await page.route("**/api/v1/**",r=>{
  const path=new URL(r.request().url()).pathname.replace("/api/v1","");let body={};
  if(path==="/session/telegram")body={csrf_token:"synthetic"};
  if(path==="/me")body={owner:{first_name:"Тест"},access:{plan:"business",plan_name:"Business",ends_at:"2026-12-01T00:00:00Z"},private_subscription:{status:canceled?"canceled":"active",ends_at:"2026-12-01T00:00:00Z",renewal_enabled:!canceled}};
  if(path==="/bots")body={bots:[]};
  if(path==="/plans")body={plans:[{slug:"business",name:"Business",prices:{rub:"500",xtr:100},offers:[{months:1,period_days:30,discount_percent:0,rub:"500",xtr:100},{months:3,period_days:90,discount_percent:5,rub:"1425",xtr:285},{months:6,period_days:180,discount_percent:10,rub:"2700",xtr:540},{months:12,period_days:360,discount_percent:15,rub:"5100",xtr:1020}]}],private_weekly:{price_usd:"15"}};
  if(path.startsWith("/payments/")){writes.push(JSON.parse(r.request().postData()));body={payment_id:1,invoice_url:"https://t.me/synthetic",expires_at:"2026-12-01T00:00:00Z"};}
  if(path==="/subscriptions/private/cancel"){writes.push(r.request().headers()["idempotency-key"]);if(fail){fail=false;return r.fulfill({status:503,json:{detail:"Временно недоступно"}})}canceled=true;body={};}
  return r.fulfill({json:body});
 });
 await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/app.html?section=subscription`);
 await expect(page.getByRole("heading",{name:"Business + приват",exact:true})).toBeVisible();
 const long=page.getByRole("button",{name:"3 мес. · −5%"});await long.focus();await expect(long).toBeFocused();await page.keyboard.press("Enter");
 await expect(page.getByText("90 дней",{exact:true})).toBeVisible();await expect(page.getByText("Экономия 75.00 ₽")).toBeVisible();
 await page.getByRole("button",{name:/1425 ₽/}).click();expect(writes[0]).toEqual({months:3,offer:"business"});
 await page.getByRole("button",{name:"Оплатить следующую неделю · $15"}).click();expect(writes[1]).toEqual({months:1,offer:"private_weekly"});
 await page.getByRole("button",{name:"Отменить продление",exact:true}).click();await expect(page.getByRole("alert").last()).toContainText("Временно недоступно");
 await page.getByRole("button",{name:"Повторить",exact:true}).click();await expect(page.getByRole("button",{name:"Возобновить продление",exact:true})).toBeVisible();expect(writes[2]).toBe(writes[3]);
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.screenshot({path:`/private/tmp/gramly-business-private-mini-${width}.png`,fullPage:true});
});
for(const width of [390,1440])test(`private invoices retain data on error ${width}`,async({page})=>{
 await page.setViewportSize({width,height:932});let fail=false;
 await page.route("https://fonts.googleapis.com/**",r=>r.fulfill({contentType:"text/css",body:""}));
 await page.route("**/api/admin/v1/**",r=>{const p=new URL(r.request().url()).pathname;
  if(p.endsWith("/payments"))return r.fulfill({json:{items:[],total:0,page:1,page_size:25,summary:{}}});
  if(p.endsWith("/private-subscriptions"))return fail?r.fulfill({status:503,json:{detail:"Ошибка чтения"}}):r.fulfill({json:{total:1,page:1,page_size:25,summary:{active:1},items:[{owner:{id:1,name:"Тестовый клиент",telegram_id:1,username:"synthetic"},subscription:{status:"active",ends_at:"2026-12-01T00:00:00Z",renewal_enabled:true},last_payment_id:7,manager_notification_status:"failed"}]}});
  if(p.endsWith("/private-subscriptions/1"))return r.fulfill({json:{subscription:{},payments:[],notifications:[{id:1,status:"failed",recipient:"manager",created_at:"2026-10-08T00:00:00Z",attempts:12}]}});
  return r.fulfill({json:null});
 });
 await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);await page.getByRole("button",{name:/Оплаты и инвойсы/}).click();await page.getByRole("button",{name:"Приват",exact:true}).click();
 await expect(page.getByRole("button",{name:"Тестовый клиент"})).toBeVisible();await expect(page.locator(".admin-private-table")).toContainText("Ошибка");
 await page.getByRole("button",{name:"Тестовый клиент"}).click();await expect(page.getByText("Менеджер · Ошибка",{exact:false})).toBeVisible();
 fail=true;await page.locator(".admin-private").getByRole("button",{name:"Обновить",exact:true}).click();await expect(page.getByRole("alert")).toContainText("Ошибка чтения");await expect(page.getByRole("button",{name:"Тестовый клиент"})).toBeVisible();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:`/private/tmp/gramly-business-private-admin-${width}.png`,fullPage:true});
});
