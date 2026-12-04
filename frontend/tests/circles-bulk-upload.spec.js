import {test,expect} from '@playwright/test';
const origin=process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin,'Local Welcome server required');
const authors=[{id:1,name:'Первый автор',status:'published',published:true},{id:2,name:'Другой автор',status:'published',published:true}];
const files=[{name:'Первый.mp4',mimeType:'video/mp4',buffer:Buffer.from('video-one')},{name:'Второй.mov',mimeType:'video/quicktime',buffer:Buffer.from('video-two')}];
async function setup(page,{username=()=> 'task89-admin',permissions=['content.view','content.edit','pricing.manage'],media,save,theme='light',waitForLock=true}={}){
  await page.emulateMedia({colorScheme:theme});
  await page.route('**/api/admin/v1/**',async route=>{
    const request=route.request(),path=new URL(request.url()).pathname.replace('/api/admin/v1/partners','');
    if(path==='/session')return route.fulfill({json:{username:username(),permissions,circles_enabled:true,ledger_mode:'test'}});
    if(path==='/circles/emoji')return route.fulfill({json:[{id:'123456789',fallback:'😀',role:'welcome'}]});
    if(path==='/media'&&media)return media(route);
    if(path==='/circles/clips'&&request.method()==='POST'&&save)return save(route);
    return route.fulfill({json:{items:path==='/circles/authors'?authors:[],page:1,has_more:false}});
  });
  if(waitForLock)await open(page);else await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=Кружки&circles_catalogue=clips`);
}
async function open(page){
  await page.goto(`${origin}/admin.html?section=GramlyPartners&circles_tab=Кружки&circles_catalogue=clips`);
  await expect(page.getByRole('region',{name:'Кружочки',exact:true})).toBeVisible();
  await expect.poll(async()=>await page.getByLabel('Добавить видео').count()+await page.getByRole('button',{name:'Загрузить несколько кружков',exact:true}).count()).toBeGreaterThan(0);
  const button=page.getByRole('button',{name:'Загрузить несколько кружков',exact:true});
  if(await button.count())await button.click();
  await expect(page.getByLabel('Добавить видео')).toBeVisible();
}
function panel(page){return page.getByRole('region',{name:'Массовая загрузка кружков',exact:true});}
async function add(page,input=files){await panel(page).getByLabel('Добавить видео').setInputFiles(input);await expect(panel(page).locator('tbody tr').first()).toBeVisible();await expect(panel(page).getByLabel('Добавить видео')).toBeEnabled();}
async function commonPrices(page){
  const batch=panel(page),shared=batch.getByRole('group',{name:'Общие параметры'});
  await batch.getByLabel('Автор по умолчанию',{exact:true}).selectOption('1');
  for(const name of ['Автор','Цена Crypto Pay','Цена Stars','Цена в рублях'])await shared.getByRole('checkbox',{name,exact:true}).check();
  await shared.getByLabel('Crypto Pay, USD',{exact:true}).fill('2,50');await shared.getByLabel('Stars',{exact:true}).fill('100');await shared.getByLabel('Цена, ₽',{exact:true}).fill('250');
  await shared.getByRole('button',{name:'Применить параметры',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Применить',exact:true}).click();
}
async function upload(page){await panel(page).getByRole('button',{name:/^Загрузить выбранные$|^Повторить выбранные незавершённые$/}).click();await page.getByRole('dialog').getByRole('button',{name:'Загрузить',exact:true}).click();}

test('bulk fields validate individually, apply selected fields, preserve overrides and save exact rich parameters',async({page})=>{
  test.slow();
  const saved=[];let mediaCount=0;
  await setup(page,{media:route=>route.fulfill({json:{id:`m-${++mediaCount}`}}),save:route=>{saved.push(route.request().postDataJSON());return route.fulfill({json:{id:saved.length}});}});
  await add(page);const batch=panel(page),shared=batch.getByRole('group',{name:'Общие параметры'});
  await batch.getByRole('button',{name:'Загрузить выбранные',exact:true}).click();
  await expect(batch.getByLabel('Название кружка 1',{exact:true})).toHaveValue('Первый');
  await expect(batch.getByLabel('Цена USD кружка 1',{exact:true})).toHaveAttribute('aria-invalid','true');expect(mediaCount).toBe(0);
  await commonPrices(page);
  await batch.getByLabel('Название кружка 2',{exact:true}).fill('Личное название');
  await batch.getByLabel('Автор кружка 2',{exact:true}).selectOption('2');
  await batch.getByLabel('Цена ₽ кружка 2',{exact:true}).fill('777');
  await batch.getByLabel('Выбрать файл Второй.mov',{exact:true}).uncheck();
  for(const name of ['Автор','Цена Crypto Pay','Цена Stars','Цена в рублях'])await shared.getByRole('checkbox',{name,exact:true}).uncheck();
  await shared.getByRole('checkbox',{name:'Цена Stars',exact:true}).check();await shared.getByLabel('Stars',{exact:true}).fill('123');
  await shared.getByLabel('Применить к',{exact:true}).selectOption('selected');
  await shared.getByRole('button',{name:'Применить параметры'}).click();await page.getByRole('dialog').getByRole('button',{name:'Применить',exact:true}).click();
  await expect(batch.getByLabel('Цена Stars кружка 1',{exact:true})).toHaveValue('123');await expect(batch.getByLabel('Цена Stars кружка 2',{exact:true})).toHaveValue('100');
  await expect(batch.getByLabel('Цена ₽ кружка 2',{exact:true})).toHaveValue('777');await expect(batch.getByLabel('Автор кружка 2',{exact:true})).toHaveValue('2');
  // Empty/whitespace sort must never become zero in bulk application.
  await shared.getByRole('checkbox',{name:'Порядок',exact:true}).check();await shared.getByLabel('Порядок в ленте',{exact:true}).fill(' ');
  await shared.getByRole('button',{name:'Применить параметры'}).click();await expect(page.getByRole('dialog')).toHaveCount(0);await expect(shared.getByLabel('Порядок в ленте',{exact:true})).toHaveAttribute('aria-invalid','true');
  await shared.getByRole('checkbox',{name:'Порядок',exact:true}).uncheck();
  const title=batch.getByLabel('Название кружка 1',{exact:true});await title.fill('Привет');await title.selectText();
  const row=batch.locator('tbody tr').first();await row.getByRole('button',{name:'Жирный',exact:true}).click();
  await title.focus();await title.evaluate(node=>node.setSelectionRange(node.value.length,node.value.length));await row.getByRole('button',{name:'Премиум-эмодзи',exact:true}).click();await row.getByRole('button',{name:'Приветствие',exact:true}).click();
  await batch.getByLabel('Выбрать файл Второй.mov',{exact:true}).check();await batch.getByLabel('Состояние кружка 2',{exact:true}).selectOption('published');
  await upload(page);await expect(batch.getByText('Кружок сохранён',{exact:true})).toHaveCount(2);
  expect(saved).toHaveLength(2);expect(saved[0]).toMatchObject({title:'Привет😀',price_cents:250,stars_price:123,rub_price_cents:25000,sort_order:0,status:'draft',rich_text:{title:[{type:'bold',offset:0,length:6},{type:'custom_emoji',offset:6,length:2,custom_emoji_id:'123456789'}]}});
  expect(saved[1]).toMatchObject({title:'Личное название',author_id:2,rub_price_cents:77700,sort_order:1,status:'published'});
  await expect(title).toBeDisabled();await batch.getByRole('button',{name:'Закрыть завершённый пакет',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'Закрыть пакет',exact:true}).click();
  expect(await page.evaluate(()=>localStorage.getItem('gramly:circles:bulk:v1:task89-admin'))).toBeNull();
});

test('confirmed leave and reload restore bytes/settings; uncertain save retains exact key/body through auth rejection and retry',async({page})=>{
  const uploads=[],requests=[];let result=0;
  await setup(page,{media:route=>{uploads.push(route.request().headers()['idempotency-key']);return route.fulfill({json:{id:'persisted-media'}});},save:route=>{
    requests.push({key:route.request().headers()['idempotency-key'],body:route.request().postDataJSON()});result++;
    return route.fulfill(result===1?{status:503,json:{detail:'Неизвестный результат'}}:result===2?{status:403,json:{detail:'Временный отказ прав'}}:{json:{id:89}});
  }});
  await add(page,[files[0]]);await commonPrices(page);await panel(page).getByLabel('Название кружка 1',{exact:true}).fill('Сохранить это');
  await page.getByRole('button',{name:'Анкеты авторов',exact:true}).click();await expect(page.getByRole('dialog')).toContainText('Пакет и файлы сохранятся');
  await page.getByRole('dialog').getByRole('button',{name:'Подтвердить',exact:true}).click();
  await page.getByRole('navigation',{name:'Управление каталогом'}).getByRole('button',{name:'Кружки',exact:true}).click();
  await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toHaveValue('Сохранить это');
  await page.evaluate(()=>{const original=window.fetch;window.uploadedFileBytes=[];window.fetch=(input,init)=>{if(init?.body instanceof FormData){const file=init.body.get('file');if(file instanceof File)void file.text().then(text=>window.uploadedFileBytes.push(text));}return original(input,init);};});
  await upload(page);await expect(panel(page).getByText('Неизвестный результат',{exact:true})).toBeVisible();
  expect(await page.evaluate(()=>window.uploadedFileBytes)).toEqual(['video-one']);
  page.on('dialog',dialog=>dialog.accept());await page.reload();
  await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toHaveValue('Сохранить это');await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toBeDisabled();
  await upload(page);await expect(panel(page).getByText('Временный отказ прав',{exact:true})).toBeVisible();await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toBeDisabled();
  await upload(page);await expect(panel(page).getByText('Кружок сохранён',{exact:true})).toBeVisible();
  expect(uploads).toHaveLength(1);expect(requests).toHaveLength(3);expect(requests[1]).toEqual(requests[0]);expect(requests[2]).toEqual(requests[0]);
  const kept=await page.evaluate(()=>{const row=JSON.parse(localStorage.getItem('gramly:circles:bulk:v1:task89-admin')).data.rows[0];return {media:row.mediaId,clip:row.clipId};});
  expect(kept).toEqual({media:'persisted-media',clip:89});
});

test('bulk storage failures block upload and account changes never expose another account package',async({page})=>{
  let username='first-admin';await setup(page,{username:()=>username});
  await page.evaluate(()=>{window.originalStorageSet=Storage.prototype.setItem;Storage.prototype.setItem=function(key,value){if(key.startsWith('gramly:circles:bulk:'))throw new DOMException('fixture','QuotaExceededError');return window.originalStorageSet.call(this,key,value);};});
  await panel(page).getByLabel('Добавить видео').setInputFiles([files[0]]);
  await expect(panel(page).getByText(/В браузере недостаточно места/)).toBeVisible();await expect(panel(page).getByRole('button',{name:'Загрузить выбранные',exact:true})).toBeDisabled();
  await page.evaluate(()=>{Storage.prototype.setItem=window.originalStorageSet;});await panel(page).getByRole('button',{name:'Повторить загрузку',exact:true}).click();
  await expect(panel(page).getByText(/В браузере недостаточно места/)).toHaveCount(0);
  page.on('dialog',dialog=>dialog.accept());username='second-admin';await open(page);await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toHaveCount(0);
  username='first-admin';await open(page);await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toHaveValue('Первый');
});

test('mixed validation sends valid rows only and reveals errors on a later page',async({page})=>{
  test.slow();
  let uploads=0,saves=0;await setup(page,{media:route=>route.fulfill({json:{id:`page-media-${++uploads}`}}),save:route=>route.fulfill({json:{id:++saves}})});
  await add(page,[...Array.from({length:21},(_,i)=>({name:`Видео-${i+1}.mp4`,mimeType:'video/mp4',buffer:Buffer.from(`v${i}`)})),{name:'Не принимать.mp4',mimeType:'video/mp4',buffer:Buffer.alloc(0)}]);
  await commonPrices(page);await panel(page).getByLabel('Цена Stars кружка 21',{exact:true}).fill('');
  await panel(page).getByRole('button',{name:'Назад по файлам',exact:true}).click();
  await upload(page);await expect.poll(()=>saves,{timeout:20_000}).toBe(20);
  await expect(panel(page).getByLabel('Цена Stars кружка 21',{exact:true})).toHaveAttribute('aria-invalid','true');
  await expect(panel(page).getByLabel('Цена Stars кружка 21',{exact:true})).toBeFocused();
  expect(uploads).toBe(20);await expect(panel(page).getByLabel('Название кружка 21',{exact:true})).toBeEnabled();
});

test('definitively rejected corrupt video may be excluded after confirmation while successes never repeat',async({page})=>{
  let uploads=0,saves=0;await setup(page,{media:route=>++uploads===1?route.fulfill({status:422,json:{detail:'Не удалось прочитать видео'}}):route.fulfill({json:{id:'valid-media'}}),save:route=>route.fulfill({json:{id:++saves}})});
  await add(page);await commonPrices(page);await upload(page);
  await expect(panel(page).getByText('Кружок сохранён',{exact:true})).toHaveCount(1);
  await panel(page).getByRole('button',{name:'Исключить отклонённый файл',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'Исключить файл',exact:true}).click();
  await expect(panel(page).getByText('Исключён после отказа',{exact:true})).toBeVisible();
  page.on('dialog',dialog=>dialog.accept());await page.reload();
  await expect(panel(page).getByText('Исключён после отказа',{exact:true})).toBeVisible();expect(uploads).toBe(2);expect(saves).toBe(1);
  await panel(page).getByRole('button',{name:'Закрыть завершённый пакет',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Закрыть пакет',exact:true}).click();
  expect(await page.evaluate(()=>localStorage.getItem('gramly:circles:bulk:v1:task89-admin'))).toBeNull();
});

test('default author affects new files only, rejects empty files by name and preserves individual overrides',async({page})=>{
  await setup(page);const batch=panel(page);await batch.getByLabel('Автор по умолчанию',{exact:true}).selectOption('1');
  await add(page,[...files,{name:'Пустое.mp4',mimeType:'video/mp4',buffer:Buffer.alloc(0)}]);
  await expect(batch.getByText(/Пустое.mp4: пустой файл/)).toBeVisible();await expect(batch.locator('tbody tr')).toHaveCount(2);
  await expect(batch.getByLabel('Автор кружка 1',{exact:true})).toHaveValue('1');await batch.getByLabel('Автор кружка 2',{exact:true}).selectOption('2');
  await batch.getByLabel('Автор по умолчанию',{exact:true}).selectOption('2');await add(page,[{...files[0],name:'Третье.mp4'}]);
  await expect(batch.getByLabel('Автор кружка 1',{exact:true})).toHaveValue('1');await expect(batch.getByLabel('Автор кружка 2',{exact:true})).toHaveValue('2');await expect(batch.getByLabel('Автор кружка 3',{exact:true})).toHaveValue('2');
  await batch.getByRole('button',{name:'Удалить из загрузки Первый.mp4',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Только эту строку',exact:true}).click();await expect(batch.locator('tbody tr')).toHaveCount(2);
  await expect(batch.getByLabel('Название кружка 1',{exact:true})).toHaveValue('Второй');await expect(batch.getByLabel('Порядок кружка 1',{exact:true})).toHaveValue('1');
});

test('another tab cannot edit the same account package and resumes after ownership is released',async({page,context})=>{
  await setup(page);await add(page,[files[0]]);await panel(page).getByLabel('Название кружка 1',{exact:true}).fill('Единственный пакет');
  const other=await context.newPage();await setup(other,{waitForLock:false});
  await expect(panel(other).getByText(/Пакет открыт в другой вкладке/)).toBeVisible({timeout:8000});
  await expect(panel(other).getByLabel('Добавить видео')).toHaveCount(0);await page.close();
  await expect(panel(other).getByLabel('Название кружка 1',{exact:true})).toHaveValue('Единственный пакет');await expect(panel(other).getByLabel('Добавить видео')).toBeEnabled();
});

test('bulk cannot bypass pricing.manage',async({page})=>{
  await setup(page,{permissions:['content.view','content.edit']});await expect(panel(page).getByText(/нужны права редактирования контента и управления ценами/)).toBeVisible();await expect(panel(page).getByLabel('Добавить видео')).toBeDisabled();
});
for(const width of [390,430,1440])for(const theme of ['light','dark'])test(`bulk responsive keyboard ${width} ${theme}`,async({page},testInfo)=>{
  await page.setViewportSize({width,height:932});await setup(page,{theme});await add(page);
  await panel(page).getByLabel('Название кружка 1',{exact:true}).focus();await panel(page).getByLabel('Название кружка 1',{exact:true}).selectText();await page.keyboard.press('ArrowRight');await page.keyboard.type(' — ещё');
  await expect(panel(page).getByLabel('Название кружка 1',{exact:true})).toHaveValue('Первый — ещё');
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
  const row=panel(page).locator('tbody tr').first();
  const selection=await row.locator('.circles-bulk-row-select').boundingBox();expect(selection.width).toBeGreaterThanOrEqual(44);expect(selection.height).toBeGreaterThanOrEqual(44);
  expect(await row.getByRole('button',{name:'Жирный',exact:true}).evaluate(node=>node.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
  await page.screenshot({path:testInfo.outputPath(`bulk-${width}-${theme}.png`),fullPage:true});
});

test('manual crop survives reload, remains per file and reaches the upload request',async({page})=>{
  const {readFileSync}=await import('node:fs');
  const clip={name:'framing.mp4',mimeType:'video/mp4',buffer:readFileSync(new URL('./fixtures/circle-crop.mp4',import.meta.url))};
  const crops=[];
  await setup(page,{media:route=>{crops.push(new URL(route.request().url()).searchParams.get('crop'));return route.fulfill({json:{id:`crop-media-${crops.length}`}});},save:route=>route.fulfill({json:{id:100+crops.length}})});
  await add(page,[clip,{...clip,name:'automatic.mp4'}]);await commonPrices(page);
  const batch=panel(page);
  await batch.getByRole('button',{name:'Выбрать область framing.mp4',exact:true}).click();
  const zoom=batch.getByRole('slider',{name:/Масштаб/});await expect(zoom).toBeEnabled();await zoom.focus();await zoom.press('End');
  await batch.getByRole('button',{name:'Сохранить область файла',exact:true}).click();
  await expect(batch.getByText('Выбрана область · 4.00×')).toBeVisible();
  await page.reload();await expect(batch.getByText('Выбрана область · 4.00×')).toBeVisible();
  await upload(page);await expect(batch.getByText('Сохранено 2 · исключено 0 · всего 2')).toBeVisible();
  expect(crops.map(v=>v?JSON.parse(v):null)).toEqual([{x:.5,y:.5,zoom:4,mode:'manual',rotation:0},null]);
});

for(const width of [390,430,1440])test(`single upload chooses area and invalidates prepared preview ${width}`,async({page},testInfo)=>{
  await page.setViewportSize({width,height:932});const paths=[];
  await setup(page,{media:route=>{paths.push(new URL(route.request().url()).searchParams.get('crop'));return route.fulfill({json:{id:'prepared-crop',preview_url:'/synthetic-preview.mp4',duration_seconds:1,size_bytes:2000}});}});
  await page.getByRole('button',{name:'Добавить кружок',exact:true}).click();
  const editor=page.getByRole('dialog');
  await editor.getByLabel('Выбрать видео',{exact:true}).setInputFiles(new URL('./fixtures/circle-crop.mp4',import.meta.url).pathname);
  const zoom=editor.getByRole('slider',{name:/Масштаб/});await expect(zoom).toBeEnabled();await zoom.focus();await zoom.press('End');
  await expect.poll(()=>editor.getByLabel('Выбор области исходного видео').evaluate(v=>v.readyState)).toBeGreaterThanOrEqual(2);
  await editor.getByRole('button',{name:'Загрузить и обработать',exact:true}).click();
  await expect(editor.getByText('Готово к проверке')).toBeVisible();expect(JSON.parse(paths[0])).toEqual({x:.5,y:.5,zoom:4,mode:'manual',rotation:0});
  await zoom.focus();await zoom.press('Home');
  await expect(editor.getByRole('button',{name:'Загрузить и обработать',exact:true})).toBeVisible();
  const rect=await editor.locator('.circles-crop-frame').boundingBox();expect(rect.width).toBeLessThanOrEqual(320.1);
  expect(await editor.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBeTruthy();
  await page.screenshot({path:testInfo.outputPath(`crop-${width}.png`)});
});


test('interrupt cancels unfinished rows, keeps committed clips and closes the package',async({page})=>{
  let saves=0,uploads=0,cancels=0;let release;
  const held=new Promise(resolve=>{release=resolve;});
  await setup(page,{media:async route=>{uploads++;if(uploads===2)await held;try{await route.fulfill({json:{id:`cancel-media-${uploads}`}});}catch{}},save:route=>route.fulfill({json:{id:++saves}})});
  await page.route('**/media/circle-uploads/*/cancel',route=>{cancels++;return route.fulfill({json:{status:'cancelled'}});});
  await add(page);await commonPrices(page);await upload(page);
  await expect.poll(()=>uploads).toBe(2);await expect(panel(page).getByText('Кружок сохранён',{exact:true})).toBeVisible();
  await panel(page).getByRole('button',{name:'Прервать обработку',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'Продолжить обработку',exact:true}).click();
  await expect(panel(page).getByRole('button',{name:'Прервать обработку',exact:true})).toBeEnabled();
  await panel(page).getByRole('button',{name:'Прервать обработку',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'Прервать обработку',exact:true}).click();
  release();await expect(panel(page).getByRole('button',{name:'Загрузить несколько кружков',exact:true})).toBeVisible();
  expect(saves).toBe(1);expect(cancels).toBe(1);
  expect(await page.evaluate(()=>localStorage.getItem('gramly:circles:bulk:v1:task89-admin'))).toBeNull();
});

test('group removal includes completed rows, preserves the catalogue and blocks unknown cancellation retries',async({page})=>{
  let saves=0,uploads=0,cancelled=false;
  await setup(page,{media:route=>{uploads++;return route.fulfill({json:{id:'group-media'}});},save:route=>{saves++;return route.fulfill(saves===1?{json:{id:1}}:{status:503,json:{detail:'Неизвестный результат'}});}});
  await page.route('**/media/circle-uploads/*/cancel',route=>route.fulfill(cancelled?{json:{status:'cancelled'}}:{status:503,json:{detail:'Повторите отмену'}}));
  await add(page);await commonPrices(page);await upload(page);
  await expect(panel(page).getByText('Неизвестный результат',{exact:true})).toBeVisible();
  await panel(page).getByLabel('Выбрать файл Первый.mp4',{exact:true}).check();
  await panel(page).getByRole('button',{name:'Удалить из загрузки Второй.mov',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'Все отмеченные',exact:true}).click();
  await expect(panel(page).locator('tbody tr')).toHaveCount(1);
  await expect(panel(page).getByText(/Отмена не подтверждена/)).toBeVisible();
  await expect(panel(page).getByRole('button',{name:'Повторить выбранные незавершённые',exact:true})).toBeDisabled();
  cancelled=true;await panel(page).getByRole('button',{name:'Удалить из загрузки Второй.mov',exact:true}).click();
  await expect(panel(page).locator('tbody tr')).toHaveCount(0);expect(saves).toBe(2);expect(uploads).toBe(2);
});

test('framing draft is isolated, cancellation restores prior frame and four rotations preserve manual selection',async({page})=>{
  await setup(page);await add(page,[{name:'frame.mp4',mimeType:'video/mp4',buffer:(await import('node:fs')).readFileSync(new URL('./fixtures/circle-crop.mp4',import.meta.url))}]);
  const batch=panel(page);await batch.getByRole('button',{name:'Выбрать область frame.mp4',exact:true}).click();
  const zoom=batch.getByRole('slider',{name:/Масштаб/});await expect(zoom).toBeEnabled();await zoom.press('End');
  await batch.getByRole('button',{name:'Отмена настройки области',exact:true}).click();
  await expect(batch.getByText('Выбрана область · 4.00×')).toHaveCount(0);
  await batch.getByRole('button',{name:'Выбрать область frame.mp4',exact:true}).click();
  await expect(zoom).toBeEnabled();await zoom.press('End');
  for(let n=0;n<4;n++)await batch.getByRole('button',{name:'Повернуть на 90° по часовой стрелке',exact:true}).click();
  await expect(batch.getByText('Поворот: 0°',{exact:true})).toBeVisible();
  await batch.getByRole('button',{name:'Сохранить область файла',exact:true}).click();
  await page.reload();await expect(batch.getByText('Выбрана область · 4.00×')).toBeVisible();
});

for(const width of [390,430,1440])test(`saved published clip reframes from master, keeps unsaved fields and retries same request ${width}`,async({page},testInfo)=>{
  await page.setViewportSize({width,height:932});await setup(page);
  const saved={id:71,title:'Опубликованный кружок',author_id:1,author_name:'Автор',media_id:'original-media',preview_url:'/old-video.mp4',
    published_at:'2026-12-01T10:00:00Z',status:'published',sort_order:3,price_cents:100,rub_price_cents:10000,stars_price:70};
  await page.route('**/api/admin/v1/partners/circles/clips*',route=>route.fulfill({json:{items:[saved],page:1,has_more:false}}));
  await page.route('**/api/admin/v1/partners/media/raw-master',route=>route.fulfill({path:new URL('./fixtures/circle-crop.mp4',import.meta.url).pathname,contentType:'video/mp4'}));
  const requests=[];let failure=true;
  await page.route('**/api/admin/v1/partners/media/circles/71/framing',route=>{
    const request=route.request();
    if(request.method()==='GET')return route.fulfill({json:{id:'original-media',source_url:'/api/admin/v1/partners/media/raw-master',preview_url:'/old-video.mp4',legacy_source:true,crop:{x:.5,y:.5,zoom:1,rotation:0,mode:'auto'}}});
    requests.push({key:request.headers()['idempotency-key'],body:request.postDataJSON()});
    return route.fulfill(failure?{status:503,json:{detail:'Обработка временно недоступна'}}:{json:{id:'reframed-media',preview_url:'/reframed.mp4',source_url:'/api/admin/v1/partners/media/raw-master',duration_seconds:1,size_bytes:1234}});
  });
  await page.reload();await page.getByRole('button',{name:'Проверить',exact:true}).click();
  const editor=page.getByRole('dialog',{name:'Модерация кружка'});
  await editor.getByLabel('Название',{exact:true}).fill('Несохранённое название');
  await editor.getByRole('button',{name:'Изменить область и поворот',exact:true}).click();
  await expect(editor.getByRole('slider',{name:/Масштаб/})).toBeEnabled();
  await editor.getByRole('button',{name:'Повернуть на 90° по часовой стрелке',exact:true}).click();
  await editor.getByRole('button',{name:'Сохранить область',exact:true}).click();
  await expect(editor.getByText('Обработка временно недоступна',{exact:true})).toBeVisible();
  await expect(editor.getByLabel('Название',{exact:true})).toHaveValue('Несохранённое название');
  await expect(editor.locator('video').last()).toHaveAttribute('src','/old-video.mp4');
  failure=false;await editor.getByRole('button',{name:'Сохранить область',exact:true}).click();
  await expect(editor.getByRole('button',{name:'Изменить область и поворот',exact:true})).toBeVisible();
  await expect(editor.locator('video')).toHaveAttribute('src','/reframed.mp4');
  await expect(editor.getByLabel('Название',{exact:true})).toHaveValue('Несохранённое название');
  expect(requests[1]).toEqual(requests[0]);expect(requests[0].body.crop.rotation).toBe(90);
  expect(await editor.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBeTruthy();
  await page.screenshot({path:testInfo.outputPath(`saved-framing-${width}.png`)});
});
