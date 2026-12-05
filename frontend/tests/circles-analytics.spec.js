import {test,expect} from '@playwright/test';
const origin=process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin,'Local Welcome server required');
const at=new Date().toISOString();
const coverage={financial:true,referrals:true,behavior:true,prepared:true,holes:0};
const meta={source_at:new Date(Date.now()-7*86400000).toISOString(),collected_at:at,stale:false,since:'2026-11-25',until:'2026-11-30',coverage};
const rate={numerator:6,denominator:100,percent:6};
const cohort={conversion:rate,repeat:{numerator:2,denominator:100,percent:2},immature:20,per_user:{rub_cents:'150',usd_cents:'10',stars:'2'},funnel:[100,80,50,30,6]};
const report={...meta,overview:{started:120,active:80,unique_opens:32,random_users:9,repeat_random_users:3,totals:{delivery:180,trial_delivery:90,like:20,dislike:3,spin:10},
  cohorts:{24:cohort,168:cohort},retention:{d1:rate,d7:rate,d30:{numerator:0,denominator:0,percent:null}},series:[{date:'2026-11-29',delivery:80,trial:40},{date:'2026-11-30',delivery:100,trial:50}]},
  referral_finance:{commission_micro:12300000,gramly_micro:3000000,paid:2000000,merchant_fee_micro:100000,network_fee_micro:10000,valuations:10,fees_unknown:0},
  payments:{summary:{invoices:30,paid:6,pending:24,refunded:1,rub_cents:15000,usd_cents:1000,stars:65},payers:5,first_payers:4,repeat_payers:1,basis:'created',groups:[{key:'cispay',invoices:30,paid:6,pending:24,refunded:1,rub_cents:15000,usd_cents:0,stars:0,charged_amount_unknown:1,merchant_amount_unknown:1}]},
  catalogue:{authors:{total:8,active:6,inactive:2},clips:{total:24,active:20,inactive:4},categories:3},
  content:[{id:7,title:'Кружок для проверки',author:'Тестовая анкета',author_id:2,category:'female',delivery:20,view:25,open:18,like:9,dislike:1}],
  reactions:{likes:90,dislikes:10,rated_clips:20,clips:[{id:7,title:'Кружок для проверки',author:'Тестовая анкета',likes:9,dislikes:1}]}};
const ref={id:11,name:'Тестовый реферер с очень длинным именем для проверки переноса текста',username:'test_referrer',starts:42,payers:6,orders:8,conversion:rate,immature:10,earned_micro:12300000,rub_cents:15000,usd_cents:1000,stars:65};
const user={id:21,name:'Тестовый покупатель',username:'test_buyer',telegram_id:999,views:20,trial_remaining:0,paid_orders:3,started_at:at,last_activity_at:at,inviter_id:11,delivery_blocked:false};
const order={id:'order-123456789',customer_id:21,customer:user,kind:'views',units:20,status:'paid',financial_status:'paid',provider:'hosted',gateway_provider:'cispay',gateway_method:'sbp',gateway_amount:15000,gateway_currency:'RUB',created_at:at,paid_at:at,charged_amount:16000,merchant_amount:14900,merchant_currency:'RUB',events:[{status:'paid',observed_at:at,source_paid_at:at}]};
async function setup(page,{partial=false,behaviorGap=false,failed=false,permissions=['analytics.view','content.view','content.edit','pricing.manage','payouts.manage','access.manage']}={}){
  const requests=[];
  let failure=failed;
  await page.emulateMedia({reducedMotion:'reduce'});
  await page.route('https://fonts.googleapis.com/**',r=>r.fulfill({contentType:'text/css',body:''}));
  await page.route('**/api/admin/v1/**',async route=>{
    const url=new URL(route.request().url()),path=url.pathname.replace('/api/admin/v1/partners','');
    requests.push({path,query:url.search,method:route.request().method()});
    if(path==='/session')return route.fulfill({json:{username:'operator',permissions,is_super_admin:false,ledger_mode:'live',circles_enabled:true}});
    if(path==='/circles/analytics/workspace'){
      if(failure)return route.fulfill({status:503,json:{detail:'Отчёт временно недоступен'}});
      return route.fulfill({json:{...report,coverage:partial?{...coverage,behavior:false,financial:false}:behaviorGap?{...coverage,behavior:false}:coverage}});
    }
    if(path==='/circles/analytics/quality')return route.fulfill({json:{data:{values:{callback_p95:0.3,callback_p50:0.2,callback_samples:50,video_p95:2,video_samples:2,responses:52,errors:0,cache_hits:20,queue_age:0}},collected_at:at,source_at:at,stale:false}});
    if(path==='/circles/referrals'&&url.searchParams.get('ranking')==='true')return route.fulfill({json:{...meta,items:[ref],page:1,has_more:false,total:1}});
    if(path==='/circles/referrals/11/report')return route.fulfill({json:{...meta,user:ref,metrics:ref,wallet:{available:'12.30',pending:'4.00',reserved:'0.00',paid:'2.00',debt:'0.00'},items:[{...user,at,payer:true,orders:3,rub_cents:15000,usd_cents:0,stars:0}],page:1,has_more:false}});
    if(path==='/circles/customers')return route.fulfill({json:{items:[user],page:1,has_more:false}});
    if(path==='/circles/customers/21/profile')return route.fulfill({json:user});
    if(path==='/circles/purchases')return route.fulfill({json:{items:[order],page:1,has_more:false}});
    if(path==='/circles/purchases/order-123456789')return route.fulfill({json:order});
    return route.fulfill({json:{items:[],page:1,has_more:false}});
  });
  return {requests,recover:()=>{failure=false;}};
}
const open=(page,tab='Аналитика')=>page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=${encodeURIComponent(tab)}`);
for(const width of [390,430,1440])test(`workspace analytics and registries remain usable at ${width}`,async({page},testInfo)=>{
  await page.setViewportSize({width,height:1000});const {requests}=await setup(page);
  await open(page);
  await expect(page.getByRole('heading',{name:'Пульс «Кружочков»'})).toBeVisible();
  await expect(page.getByText('Финансовые данные сверены',{exact:true})).toBeVisible();
  await expect(page.getByText(/^Обновлено:/)).toBeVisible();
  await expect(page.getByText(/^Самый ранний срез периода:/)).toContainText('не последнего обновления');
  await expect(page.locator('.studio-metric').filter({hasText:'Начали новый бот'}).locator('strong')).toHaveText('120');
  const nav=page.getByRole('navigation',{name:'Разделы магазина'});
  expect(await nav.getByRole('button').allTextContents()).toEqual(['Аналитика','Рефералы','Пользователи','Платежи','Кружки','Тарифы','Задания','Уведомления','Акции']);
  await page.getByLabel('Период · Москва').selectOption('30');await expect(page).toHaveURL(/cw_period=30/);
  await page.getByRole('button',{name:'Вовлечённость',exact:true}).click();
  await expect(page.getByText('Удержание D7',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Контент',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Контент за выбранный период'})).toBeVisible();
  await expect(page.getByRole('link',{name:'Кружок для проверки'})).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:testInfo.outputPath('content.png'),fullPage:true});
  await page.getByRole('button',{name:'Качество',exact:true}).click();
  await expect(page.locator('.studio-metric').filter({hasText:'Кнопки · p95'}).locator('strong')).toHaveText('300 мс');
  await expect(page.locator('.studio-metric').filter({has:page.getByText('Видео · p95',{exact:true})}).locator('strong')).toHaveText('—');
  await nav.getByRole('button',{name:'Рефералы',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Кто приводит покупателей'})).toBeVisible();
  await expect(page.getByText('42',{exact:true})).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.getByRole('button',{name:'Финансы',exact:true}).click();
  await expect(page.getByText('Gramly до расходов',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Привлечение',exact:true}).click();
  await page.screenshot({path:testInfo.outputPath('referrals.png'),fullPage:true});
  await page.getByRole('button',{name:ref.name,exact:true}).click();
  await expect(page).toHaveURL(/cw_referrer=11/);
  await expect(page.getByRole('heading',{name:'Приглашённые выбранной когорты'})).toBeVisible();
  await page.getByRole('button',{name:'Оплаты рефералов',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Платежи',exact:true})).toBeVisible();
  await expect(page.getByLabel('ID пригласившего',{exact:true})).toHaveValue('11');
  await page.getByRole('combobox',{name:'Касса',exact:true}).selectOption('cispay');
  await page.getByRole('combobox',{name:'Способ',exact:true}).selectOption('sbp');
  await expect(page).toHaveURL(/cw_provider=cispay/);
  await page.getByRole('button',{name:'order-123456',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Детали платежа'})).toBeVisible();
  await page.getByRole('button',{name:'К платежам',exact:true}).click();
  await page.screenshot({path:testInfo.outputPath('payments.png'),fullPage:true});
  await nav.getByRole('button',{name:'Пользователи',exact:true}).click();
  await page.getByRole('button',{name:user.name,exact:true}).click();
  await expect(page).toHaveURL(/cw_user=21/);await page.reload();
  await expect(page.getByRole('heading',{name:user.name,exact:true})).toBeVisible();
  await page.getByRole('button',{name:'К пользователям',exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:testInfo.outputPath('users.png'),fullPage:true});
  expect(requests.every(r=>r.method==='GET')).toBe(true);
});
test('partial coverage, retry and period keyboard preserve truthful metrics',async({page})=>{
  const {recover,requests}=await setup(page,{partial:true,failed:true});await open(page);
  await expect(page.getByText('Отчёт временно недоступен')).toBeVisible();recover();
  await page.getByRole('button',{name:'Повторить загрузку',exact:true}).click();
  await expect(page.getByText('Данные ещё сверяются',{exact:true})).toBeVisible();
  await expect(page.locator('.studio-metric').filter({hasText:'Первая оплата за 24 часа'}).locator('strong')).toHaveText('—');
  await page.getByLabel('Период · Москва').selectOption('custom');
  await page.getByLabel('С',{exact:true}).fill('2026-11-26');await page.getByLabel('По',{exact:true}).fill('2026-11-30');
  await page.getByRole('button',{name:'Применить',exact:true}).click();
  await expect.poll(()=>requests.at(-1)?.query).toContain('since=2026-11-26');
  await page.getByRole('combobox',{name:'Учёт',exact:true}).selectOption('true');
  await expect.poll(()=>requests.at(-1)?.query).toContain('is_test=true');
});
test('analytics navigation obeys real screen permissions',async({page})=>{
  const {requests}=await setup(page,{permissions:['content.view']});await open(page);
  const nav=page.getByRole('navigation',{name:'Разделы магазина'});await expect(nav).toBeVisible();
  await expect(nav.getByRole('button',{name:'Аналитика',exact:true})).toHaveCount(0);
  expect(requests.some(r=>r.path.startsWith('/circles/analytics'))).toBe(false);
});

test('financial conversion stays independent from incomplete behavioral funnel',async({page})=>{
  await setup(page,{behaviorGap:true});await open(page);
  await expect(page.locator('.studio-metric').filter({hasText:'Первая оплата за 24 часа'}).locator('strong')).toHaveText('6%');
  await expect(page.getByText('Недостаточно данных для подтверждённой воронки.',{exact:true})).toBeVisible();
  await expect(page.locator('.cw-detail-list').filter({hasText:'Повторная покупка за 7 дней'})).toContainText('2%');
});
