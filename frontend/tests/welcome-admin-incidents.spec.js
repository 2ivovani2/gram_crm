import {test,expect} from '@playwright/test';
test.skip(!process.env.WELCOME_CATALOG_TEST_URL,'Local Welcome server required');

for(const width of [390,430,1440]){
test(`all admins can read View accounts without operator controls ${width}`,async({page},testInfo)=>{
  await page.setViewportSize({width,height:932});
  await page.route('**/api/admin/v1/**',route=>route.fulfill({json:route.request().url().includes('/view/accounts')?{
    can_manage:false,healthy:3,minimum:3,available:true,api_configured:true,
    alert_recipients:[],items:[{id:1,telegram_id:123,label:'Технический аккаунт',status:'healthy',checked_at:null,assigned_channels:2,last_error:''}],
  }:null}));
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);
  await page.getByRole('button',{name:/GramlyView/}).click();
  await expect(page.getByText('Технический аккаунт',{exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'Проверить сейчас'})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Отключить',exact:true})).toHaveCount(0);
  await expect(page.getByLabel('Выбрать файлы')).toHaveCount(0);
  if(width===1440)await page.screenshot({path:testInfo.outputPath('gramly-view-admin-readonly.png'),fullPage:true});
});

test(`invoice loading failure is not an empty ledger and retry restores paid invoice ${width}`,async({page},testInfo)=>{
  let fail=true;
  await page.setViewportSize({width,height:932});
  await page.route('**/api/admin/v1/**',async route=>{
    if(!route.request().url().includes('/payments?'))return route.fulfill({json:null});
    if(fail)return route.fulfill({status:503,json:{detail:'Временная ошибка'}});
    return route.fulfill({json:{items:[{id:12,status:'paid',amount_rub:'419.00',provider:'crypto_pay',created_at:'2026-08-20T15:54:58Z',owner:{name:'Владелец',username:'test',telegram_id:123},plan:{name:'Business'}}],total:1,page_size:25,summary:{count:1,paid_rub:'419.00'}}});
  });
  await page.goto(`${process.env.WELCOME_CATALOG_TEST_URL}/admin.html`);
  await page.getByRole('button',{name:/инвойсы/i}).click();
  await expect(page.getByRole('alert')).toContainText('Не удалось загрузить инвойсы');
  await expect(page.getByText('По текущим фильтрам инвойсов нет.')).toHaveCount(0);
  fail=false;
  await page.getByRole('button',{name:'Обновить инвойсы'}).click();
  await expect(page.locator('.invoice-row')).toContainText('#12');
  await expect(page.locator('.invoice-row')).toContainText('Оплачен');
  if(width===1440)await page.screenshot({path:'/tmp/gramly-invoice-recovery.png',fullPage:true});
});

}
