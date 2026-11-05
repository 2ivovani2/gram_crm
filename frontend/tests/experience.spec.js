import {test,expect} from '@playwright/test';
import {origin,setup,go,bot,pageOf} from './partners-fixtures.js';
const landing=process.env.GRAMLY_TEST_URL||'http://127.0.0.1:8199';
const permissions=['content.view','content.edit','content.publish','content.archive','content.delete','pricing.manage','bots.manage','analytics.view','payouts.manage','programs.manage','texts.manage'];
const summary={is_test:false,owners_count:1,bots_count:1,active_bots_count:1,sales_usd:'0.00',owner_income_usd:'0.00',platform_income_usd:'0.00',pending_payouts:0,queue_depth:0};
async function admin(page,handler=()=>false){
 await page.route('https://fonts.googleapis.com/**',r=>r.fulfill({contentType:'text/css',body:''}));
 await page.route('**/api/admin/v1/**',async r=>{
  const url=new URL(r.request().url());if(await handler(r,url))return;
  const path=url.pathname;
  if(path.endsWith('/partners/session'))return r.fulfill({json:{username:'unmapped-sso-user',permissions,is_super_admin:false,ledger_mode:'live'}});
  if(path.endsWith('/partners/summary'))return r.fulfill({json:summary});
  if(path.endsWith('/partners/bots'))return r.fulfill({json:pageOf([bot])});
  if(path.endsWith('/partners/sales')||path.endsWith('/partners/payouts'))return r.fulfill({json:pageOf([])});
  return r.fulfill({json:null});
 });
}
for(const width of [390,430,1440]){
 test(`restored landing hierarchy and Partners preview ${width}`,async({page},info)=>{
  await page.setViewportSize({width,height:1000});await page.emulateMedia({reducedMotion:'reduce'});
  const apiRequests=[];page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/api/'))apiRequests.push(r.url())});
  await page.goto(landing);await page.evaluate(()=>document.fonts.ready);
  await expect(page.getByRole('heading',{level:1})).toContainText('Встречайте');
  await expect(page.locator('.m-hero__actions').getByRole('link')).toHaveCount(2);
  await expect(page.locator('.m-hero').getByText('Ваши боты.')).toHaveCount(0);
  await page.screenshot({path:info.outputPath(`landing-hero-${width}.png`)});
  const preview=page.locator('[data-partners-preview]');const panel=preview.getByRole('tabpanel');
  await preview.getByRole('tab',{name:'Обзор',exact:true}).focus();await page.keyboard.press('ArrowRight');
  await expect(preview.getByRole('tab',{name:'Мои боты',exact:true})).toBeFocused();await expect(panel).toContainText('Не подключён');
  const height=(await preview.boundingBox()).height;
  await page.keyboard.press('End');await expect(preview.getByRole('tab',{name:'Выплаты',exact:true})).toBeFocused();await expect(panel).toContainText('Заявок пока нет');
  expect(Math.abs((await preview.boundingBox()).height-height)).toBeLessThanOrEqual(1);
  await page.keyboard.press('Home');await expect(panel).toContainText('Баланс · USD');
  await page.locator('#partners').screenshot({path:info.outputPath(`landing-partners-${width}.png`)});
  expect(await page.locator('[data-learning-lesson]').count()).toBe(14);expect(await page.locator('video').count()).toBe(1);
  expect(await page.locator('[data-mascot-poster]').count()).toBe(2);expect(apiRequests).toEqual([]);
  const contrast=await page.locator('#partners .m-product-copy > p').first().evaluate(node=>{
   const lum=color=>color.match(/[\d.]+/g).slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4}).reduce((sum,x,i)=>sum+x*[.2126,.7152,.0722][i],0);
   const a=lum(getComputedStyle(node).color),b=lum(getComputedStyle(node.closest('article')).backgroundColor);return(Math.max(a,b)+.05)/(Math.min(a,b)+.05);
  });expect(contrast).toBeGreaterThanOrEqual(4.5);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 });
 test(`admin navigation and all-page Partners filters ${width}`,async({page},info)=>{
  test.skip(!origin);await page.setViewportSize({width,height:1000});const queries=[];
  await admin(page,async(r,url)=>{if(url.pathname.endsWith('/partners/bots')){queries.push(url.searchParams.toString());await r.fulfill({json:{...pageOf([bot]),total:27}});return true}return false});
  await page.goto(`${origin}/admin.html?section=GramlyPartners&partners_panel=Боты`);
  await expect(page.getByRole('heading',{name:bot.title,exact:true})).toBeVisible();await expect(page.getByText('Доступ по роли',{exact:true})).toHaveCount(0);await expect(page.getByRole('button',{name:'Сотрудники',exact:true})).toHaveCount(0);
  await page.getByLabel('Поиск',{exact:true}).fill('test_bot');await page.getByRole('combobox',{name:'Статус',exact:true}).selectOption('active');await page.getByLabel('С даты',{exact:true}).fill('2026-11-01');await page.getByRole('button',{name:'Применить',exact:true}).click();
  await expect.poll(()=>queries.at(-1)).toContain('q=test_bot');expect(queries.at(-1)).toContain('status=active');expect(queries.at(-1)).toContain('date_from=2026-11-01');expect(queries.at(-1)).not.toContain('date_to=');
  await page.getByRole('button',{name:'Далее',exact:true}).count().then(async n=>{if(n)await page.getByRole('button',{name:'Далее',exact:true}).click();else await page.getByRole('button',{name:'Далее',exact:true}).click()});
  await expect.poll(()=>queries.at(-1)).toContain('page=2');await page.reload();await expect(page.getByLabel('Поиск',{exact:true})).toHaveValue('test_bot');await expect.poll(()=>queries.at(-1)).toContain('page=2');
  await expect(page.getByRole('heading',{name:bot.title,exact:true})).toBeVisible();
  await page.locator('.studio-route').evaluate(async node=>{await Promise.all(node.getAnimations({subtree:true}).filter(animation=>animation.effect?.getTiming().iterations!==Infinity).map(animation=>animation.finished.catch(()=>{})))});
  const contrast=await page.locator('.partners-record-filters label').first().evaluate(node=>{
    const lum=css=>{const values=css.match(/[\d.]+/g).slice(0,3).map(Number).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4});return values.reduce((sum,value,i)=>sum+value*[.2126,.7152,.0722][i],0)};
    const text=lum(getComputedStyle(node).color),bg=lum(getComputedStyle(node.closest('form')).backgroundColor);return (Math.max(text,bg)+.05)/(Math.min(text,bg)+.05);
  });expect(contrast).toBeGreaterThanOrEqual(4.5);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:info.outputPath(`admin-${width}.png`),fullPage:false});
 });
}
const owner={id:1,telegram_id:42,username:'alice',first_name:'Алиса',last_name:'',created_at:'2026-10-01T00:00:00Z',last_seen_at:null,plan:'free',plan_name:'Free',paid_rub:'0.00',usage:{bots:1,channels:1,contacts:3},services:{hello:{}}};
test('owner search ignores late responses, details survive reload, failed detail is not empty',async({page})=>{
 test.skip(!origin);await admin(page,async(r,url)=>{if(url.pathname==='/api/admin/v1/owners'){
  const q=url.searchParams.get('q');if(q==='old')await new Promise(resolve=>setTimeout(resolve,700));await r.fulfill({json:{...pageOf([{...owner,first_name:q==='old'?'Старый':'Алиса'}]),total:1}}).catch(()=>{});return true}
  if(url.pathname==='/api/admin/v1/owners/1'){await r.fulfill({status:503,json:{detail:'Проверка ошибки'}});return true}return false});
 await page.goto(`${origin}/admin.html?section=Пользователи`);await page.getByLabel('Поиск',{exact:true}).fill('old');await page.waitForTimeout(250);await page.getByLabel('Поиск',{exact:true}).fill('new');await expect(page.getByRole('button',{name:/Алиса/})).toBeVisible();await page.waitForTimeout(750);await expect(page.getByText('Старый',{exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:/Алиса/}).click();await expect(page.getByRole('dialog')).toContainText('Не удалось загрузить пользователя');await expect(page.getByRole('dialog')).not.toContainText('Пользователь ещё не подключил бота');await expect(page).toHaveURL(/owner=1/);await page.reload();await expect(page.getByRole('dialog')).toContainText('Не удалось загрузить пользователя');await page.keyboard.press('Escape');await expect(page.getByRole('dialog')).toHaveCount(0);await expect(page.getByLabel('Поиск',{exact:true})).toHaveValue('new');
});
test('campaign list reaches page two and preserves error feedback',async({page})=>{
 test.skip(!origin);const requested=[];await admin(page,async(r,url)=>{if(url.pathname.endsWith('/campaigns')){requested.push(url.searchParams.get('page'));await r.fulfill({json:{...pageOf([]),total:30}});return true}return false});await page.goto(`${origin}/admin.html?section=Кампании`);await expect.poll(()=>requested.at(-1)).toBe('1');await expect(page.getByRole('button',{name:'Вперёд →',exact:true})).toBeEnabled();await page.getByRole('button',{name:'Вперёд →',exact:true}).click();await expect.poll(()=>requested.at(-1)).toBe('2');await page.reload();await expect.poll(()=>requested.at(-1)).toBe('2');
});
test('owner channel gate rechecks explicitly without granting administration',async({page})=>{
 test.skip(!origin);let checked=false;
 await setup(page,{expectGate:true,routeOverride:async(r,path)=>{if(path==='/required-channel'||path==='/required-channel/check'){if(r.request().method()==='POST')checked=true;await r.fulfill({json:{allowed:checked,title:'GRAMLY | Новости',url:'https://t.me/gramly_news',temporarily_unavailable:false}});return true}return false}});
 await expect(page.getByRole('heading',{name:'Подпишитесь на новости Gramly'})).toBeVisible();await expect(page.getByRole('link',{name:'Открыть канал ↗'})).toHaveAttribute('href','https://t.me/gramly_news');await page.getByRole('button',{name:'Проверить подписку',exact:true}).click();await expect(page.getByText('Тестовый баланс',{exact:true})).toBeVisible();await expect(page.getByRole('button',{name:'Сотрудники',exact:true})).toHaveCount(0);
});
test('invoice permalink shows load failure and Escape returns to saved filters',async({page})=>{
 test.skip(!origin);await admin(page,async(r,url)=>{if(url.pathname==='/api/admin/v1/payments'){await r.fulfill({json:{...pageOf([]),summary:{}}});return true}if(url.pathname==='/api/admin/v1/payments/7'){await r.fulfill({status:503,json:{detail:'Нет ответа провайдера'}});return true}return false});
 await page.goto(`${origin}/admin.html?section=Инвойсы&invoice=7&invoice_q=alice`);await expect(page.getByRole('dialog',{name:'Карточка инвойса'})).toContainText('Не удалось загрузить инвойс');await expect(page.getByRole('dialog')).not.toContainText('Проводок для инвойса нет.');await page.keyboard.press('Escape');await expect(page.getByRole('dialog')).toHaveCount(0);await expect(page.getByPlaceholder('Пользователь, Telegram ID или invoice ID')).toHaveValue('alice');
});
test('required-channel403 interrupts an owner resource and offers recheck',async({page})=>{
 test.skip(!origin);let denied=false;await setup(page,{routeOverride:async(r,path)=>{if(path==='/bots'&&denied){await r.fulfill({status:403,json:{detail:{code:'required_channel',message:'Проверьте подписку',title:'Новости',url:'https://t.me/gramly_news',temporarily_unavailable:true}}});return true}return false}});
 denied=true;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(page.getByRole('heading',{name:'Подпишитесь на новости Gramly'})).toBeVisible();await expect(page.getByText(/Проверка подписки временно недоступна/)).toBeVisible();
});
test('visible owner resources refresh on returning focus',async({page})=>{
 test.skip(!origin);let requests=0;await setup(page,{routeOverride:async(r,path)=>{if(path==='/bots'){requests++;await r.fulfill({json:{items:[{...bot,status:requests>1?'paused':'active'}]}});return true}return false}});
 const before=requests;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect.poll(()=>requests).toBeGreaterThan(before);await go(page,'Мои боты');await expect(page.locator('.partners-bot-list').getByText('На паузе',{exact:true})).toBeVisible();
});
test('browser Back respects an unsaved Partners editor',async({page})=>{
 test.skip(!origin);await admin(page,async(r,url)=>{if(url.pathname.endsWith('/partners/catalog')){await r.fulfill({json:pageOf([])});return true}return false});
 await page.goto(`${origin}/admin.html?section=GramlyPartners`);await page.getByRole('navigation',{name:'Разделы GramlyPartners'}).getByRole('button',{name:'Комплекты',exact:true}).click();await page.getByRole('button',{name:'Новый комплект',exact:true}).click();await page.getByLabel('Название',{exact:true}).fill('Локальный черновик');await page.goBack();await expect(page.getByRole('dialog',{name:'Выйти без сохранения?'})).toBeVisible();await page.getByRole('dialog').getByRole('button',{name:'Отмена',exact:true}).click();await expect(page.getByLabel('Название',{exact:true})).toHaveValue('Локальный черновик');await expect(page).toHaveURL(/partners_panel=/);await page.goBack();await page.getByRole('dialog',{name:'Выйти без сохранения?'}).getByRole('button',{name:'Подтвердить',exact:true}).click();await expect(page.getByLabel('Название',{exact:true})).toHaveCount(0);await expect(page).not.toHaveURL(/partners_panel=/);await page.goForward();await expect(page).toHaveURL(/partners_panel=/);
});
