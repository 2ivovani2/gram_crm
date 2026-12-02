import {test,expect} from '@playwright/test';
const origin=process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin,'Local Welcome server required');
const at=new Date().toISOString();
const task={id:1,title:'Канал с очень длинным названием для проверки переноса строки',kind:'channel',target:1,reward_kind:'views',reward:3,published:true,revision:1,channel_id:-100123456789,channel_url:'https://t.me/test_channel',channel_check_status:'ready',channel_checked_at:at,is_test:false};
const report={source_at:at,collected_at:at,stale:false,since:'2026-12-01',until:'2026-12-01',coverage:{state:'partial',durable:true,behavior:false},summary:{rewarded:2,issued_views:6,opens:null,checks:null,sent:25,clicked:null,orders_paid:1,unknown:1,opted_out:1,delivery_unavailable:2},items:[]};
async function setup(page,{readonly=false,analyticsOnly=false}={}){
  const requests=[];let failSave=false;
  await page.emulateMedia({reducedMotion:'reduce'});
  await page.route('https://fonts.googleapis.com/**',r=>r.fulfill({contentType:'text/css',body:''}));
  await page.route('**/api/admin/v1/**',async route=>{
    const request=route.request(),url=new URL(request.url()),path=url.pathname.replace('/api/admin/v1/partners','');
    requests.push({path,method:request.method(),body:request.postDataJSON()});
    if(path==='/session')return route.fulfill({json:{username:'operator',permissions:analyticsOnly?['analytics.view']:readonly?['content.view']:['content.view','content.edit','analytics.view'],is_super_admin:false,ledger_mode:'live',circles_enabled:true}});
    if(path==='/circles/tasks/check-channel')return route.fulfill({json:{channel_id:task.channel_id,title:task.title,channel_check_status:'ready',channel_checked_at:at}});
    if(path==='/circles/task-channels')return route.fulfill({json:{items:[{channel_id:task.channel_id,title:task.title,admin_ready:true}],has_more:false}});
    if(path==='/circles/tasks/1/claims')return route.fulfill({json:{items:[{customer_id:17,name:'Пользователь проверки',reward:3,claimed_at:at}],page:1,has_more:false}});
    if(path==='/circles/tasks/1')return route.fulfill({json:task});
    if(path==='/circles/tasks'){
      if(request.method()==='POST'&&failSave)return route.fulfill({status:422,json:{detail:'Telegram временно недоступен. Повторите проверку'}});
      return route.fulfill({json:request.method()==='GET'?{items:[task],page:1,has_more:false}:task});
    }
    if(path.startsWith('/circles/analytics/'))return route.fulfill({json:{...report,items:path.endsWith('/tasks')?[{task_id:1,channel_title:task.title,opens:null,checks:null,rewarded:2,issued_views:6,errors:0}]:[{campaign_id:7,kind:'clip',sent:25,clicked:5,ctr:{numerator:5,denominator:25,percent:20},purchase_conversion:{numerator:1,denominator:2,percent:50},orders_paid:1,immature:3,rub_cents:10000,usd_cents:0,stars:0}]}});
    if(path==='/circles/notifications/policy')return route.fulfill({json:{enabled:true,new_tasks:true,new_clips:true,recurring:true,runtime_enabled:true}});
    if(path==='/circles/notifications/templates')return route.fulfill({json:[{id:1,kind:'task',message:'Хочешь просмотры бесплатно? ✨',enabled:true,rich_text:{message:[]}}]});
    if(path==='/circles/notifications/templates/1')return route.fulfill({json:{id:1,...request.postDataJSON()}});
    if(path==='/circles/notifications/campaigns/7/recipients')return route.fulfill({json:{items:[{id:1,customer_id:17,template_id:1,status:'sent',sent_at:at,clicked_at:at}],has_more:false}});
    if(path==='/circles/notifications/campaigns')return route.fulfill({json:{items:[{id:7,kind:'clip',created_at:at,ready_at:at}],page:1,has_more:false}});
    if(path==='/circles/emoji')return route.fulfill({json:[]});
    return route.fulfill({json:{items:[],page:1,has_more:false}});
  });
  return {requests,fail:()=>{failSave=true;}};
}
const open=(page,tab,extra='')=>page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent(tab)}${extra}`);
for(const width of [390,430,1440]){
  test(`tasks details, reward history and truthful analytics at ${width}`,async({page})=>{
    await page.setViewportSize({width,height:1000});await setup(page);await open(page,'Задания');
    await expect(page.getByRole('heading',{name:'Задания за подписку'})).toBeVisible();
    await page.getByRole('button',{name:task.title,exact:true}).click();
    await expect(page.getByRole('heading',{name:'Настройки задания'})).toBeVisible();
    await expect(page.getByText('Пользователь проверки',{exact:true})).toBeVisible();
    await page.reload();await expect(page.getByLabel('Бесплатных просмотров')).toHaveValue('3');
    await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await page.screenshot({path:`output/circles-tasks-campaigns-20261201/task-${width}.png`,fullPage:true});
    await page.getByRole('group',{name:'Раздел заданий',exact:true}).getByRole('button',{name:'Аналитика',exact:true}).click();
    await expect(page.getByText('Покрытие неполное',{exact:true})).toBeVisible();
    await expect(page.locator('.studio-metric').filter({hasText:'Открыли задания'}).locator('strong')).toHaveText('—');
    await expect(page.locator('.studio-metric').filter({hasText:'Выдано просмотров'}).locator('strong')).toHaveText('6');
    await page.getByLabel('Период · Москва').selectOption('7');await expect(page).toHaveURL(/cw_period=7/);
  });
  test(`notification scenarios templates and campaign report at ${width}`,async({page})=>{
    await page.setViewportSize({width,height:1000});const {requests}=await setup(page);await open(page,'Уведомления');
    await expect(page.getByRole('heading',{name:'Уведомления «Кружочков»'})).toBeVisible();
    await expect(page.getByText(/Новые задания и кружки отправляются после публикации/)).toBeVisible();
    await page.getByLabel('Включить рекламные уведомления').uncheck();await page.getByRole('button',{name:'Сохранить сценарии'}).click();
    await expect.poll(()=>requests.some(r=>r.path.endsWith('/policy')&&r.method==='PUT'&&r.body.enabled===false)).toBe(true);
    await page.getByRole('button',{name:'Шаблоны',exact:true}).click();
    await page.getByLabel('Текст уведомления',{exact:true}).fill('Пупсик, заглянешь? 👀');
    await page.getByRole('button',{name:'Сохранить шаблон'}).click();
    await expect(page.getByText('Шаблон сохранён.',{exact:true})).toBeVisible();
    await page.getByRole('group',{name:'Раздел уведомлений',exact:true}).getByRole('button',{name:'Кампании',exact:true}).click();
    await page.getByRole('button',{name:'Новые кружки · №7',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Получатели кампании №7'})).toBeVisible();
    await expect(page.getByRole('table',{name:'Получатели уведомлений'})).toContainText('Принято Telegram');
    await page.reload();await expect(page.getByRole('heading',{name:'Получатели кампании №7'})).toBeVisible();
    await page.getByRole('group',{name:'Раздел уведомлений',exact:true}).getByRole('button',{name:'Аналитика',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Эффективность кампаний'})).toBeVisible();
    await expect(page.getByText('Доставка недоступна',{exact:true})).toBeVisible();
    await expect(page.getByRole('table',{name:'Аналитика уведомлений'})).toContainText('1 из 2');
    await page.getByRole('button',{name:'Новые кружки · №7',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Получатели кампании №7'})).toBeVisible();
    await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await page.screenshot({path:`output/circles-tasks-campaigns-20261201/notifications-${width}.png`,fullPage:true});
  });
}
test('task validation failure retains draft and allows retry',async({page})=>{
  const {fail,requests}=await setup(page);await open(page,'Задания');await page.getByRole('button',{name:'Добавить задание'}).click();
  await page.getByLabel('Ссылка на канал',{exact:true}).fill('https://t.me/test_channel');await page.getByLabel('Бесплатных просмотров').fill('5');
  await page.getByRole('button',{name:'Проверить канал'}).click();await expect(page.getByText('Бот — администратор',{exact:true})).toBeVisible();
  fail();await page.getByRole('button',{name:'Сохранить задание'}).click();
  await expect(page.getByText('Telegram временно недоступен. Повторите проверку',{exact:true})).toBeVisible();
  await expect(page.getByLabel('Бесплатных просмотров')).toHaveValue('5');
  expect(requests.some(r=>r.path==='/circles/tasks'&&r.method==='POST'&&r.body.reward===5&&r.body.reward_kind==='views')).toBe(true);
});
test('read-only content access cannot change tasks or campaigns',async({page})=>{
  await setup(page,{readonly:true});await open(page,'Задания');await expect(page.getByRole('button',{name:'Добавить задание'})).toHaveCount(0);
  await page.getByRole('button',{name:task.title,exact:true}).click();await expect(page.getByRole('button',{name:'Сохранить задание'})).toBeDisabled();
  await open(page,'Уведомления');await expect(page.getByRole('button',{name:'Сохранить сценарии'})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Аналитика',exact:true})).toHaveCount(0);
});

test('analytics-only access reads reports without requesting content management',async({page})=>{
  const {requests}=await setup(page,{analyticsOnly:true});await open(page,'Задания');
  await expect(page.getByRole('heading',{name:'Результаты заданий'})).toBeVisible();
  await page.getByRole('navigation',{name:'Разделы магазина'}).getByRole('button',{name:'Уведомления',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Эффективность кампаний'})).toBeVisible();
  expect(requests.some(r=>r.path==='/circles/tasks'||r.path==='/circles/notifications/policy')).toBe(false);
});
