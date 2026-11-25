import {test,expect} from '@playwright/test';
const origin=process.env.WELCOME_CATALOG_TEST_URL;
test.skip(!origin,'Local Welcome server required');
test('bulk model preserves independent fields, validates order, protects emoji fallback and assigns consecutive sort',async({page})=>{
  await page.goto(`${origin}/admin.html`);
  const result=await page.evaluate(async()=>{
    const m=await import('/src/circles-bulk-model.ts');let n=0;
    let draft=m.addBulkRows(m.emptyBulkDraft({id:1,name:'A',published:true}),[new File(['a'],'one.mp4'),new File(['b'],'two.mov')],()=>`stable-key-${++n}`);
    draft.rows=draft.rows.map((row,i)=>({...row,usd:'2.50',stars:'100',rub:'250',title:{text:i?'other':'😀 one',spans:i?[]:[{type:'custom_emoji',offset:0,length:2,custom_emoji_id:'123456789'}]}}));
    draft.common={...draft.common,title:{text:'different',spans:[]},usd:'99',stars:'150',rub:'88',order:' '};
    draft.fields=['order'];const invalidOrder=m.validateBulkCommon(draft).order;
    draft.fields=['stars'];draft.scope='selected';draft.rows[1].selected=false;
    const prices=m.applyBulkValues(draft);
    draft.fields=['title'];const titleOnly=m.applyBulkValues(draft);
    draft.fields=['formatting'];draft.common.title={text:'😀 example',spans:[{type:'custom_emoji',offset:0,length:2,custom_emoji_id:'123456789'}]};draft.scope='all';
    const formattingOnly=m.applyBulkValues(draft);
    draft.common.title={text:'sample',spans:[{type:'bold',offset:0,length:6}]};
    const fullBold=m.applyBulkValues(draft);
    draft.common.order='25';draft.fields=['order'];const sorted=m.applyBulkValues(draft);
    const appended=m.addBulkRows(sorted,[new File(['c'],'third.mp4')],()=>`stable-key-${++n}`);
    return {orders:draft.rows.map(r=>r.order),invalidOrder,prices:prices.rows.map(r=>({usd:r.usd,stars:r.stars,rub:r.rub,title:r.title.text})),
      titleError:titleOnly.rows[0].formattingError,formatting:formattingOnly.rows.map(r=>({error:r.formattingError,title:r.title.text,spans:r.title.spans})),
      bold:fullBold.rows.map(r=>r.title.spans),sorted:sorted.rows.map(r=>r.order),appended:appended.rows.map(r=>r.order)};
  });
  expect(result.orders).toEqual(['0','1']);expect(result.invalidOrder).toContain('целый порядок');
  expect(result.prices).toEqual([{usd:'2.50',stars:'150',rub:'250',title:'😀 one'},{usd:'2.50',stars:'100',rub:'250',title:'other'}]);
  expect(result.titleError).toContain('эмодзи');expect(result.formatting[0].error).toBeUndefined();expect(result.formatting[1].error).toContain('не подходит');
  expect(result.formatting[1].spans).toEqual([]);expect(result.bold).toEqual([[{type:'bold',offset:0,length:6}],[{type:'bold',offset:0,length:5}]]);
  expect(result.sorted).toEqual(['25','26']);expect(result.appended).toEqual(['25','26','27']);
});
test('restored uncertain save keeps frozen body, rejects corrupted partial payload and duplicate keys',async({page})=>{
  await page.goto(`${origin}/admin.html`);
  const result=await page.evaluate(async()=>{
    const m=await import('/src/circles-bulk-model.ts');let n=0;
    const draft=m.addBulkRows(m.emptyBulkDraft({id:1,name:'A'}),[new File(['a'],'one.mp4')],()=>`stable-key-${++n}`);
    const row=draft.rows[0];Object.assign(row,{usd:'1',rub:'100',stars:'50',mediaId:'media',status:'saving'});row.attempt=m.clipPayload(row);
    const resumed=m.resumeBulkDraft(m.checkedBulkDraft(draft));let damaged=false,duplicates=false;
    try{m.checkedBulkDraft({...draft,rows:[{...row,attempt:{...row.attempt,stars_price:undefined}}]});}catch{damaged=true;}
    try{m.checkedBulkDraft({...draft,rows:[row,{...row}]});}catch{duplicates=true;}
    return {status:resumed.rows[0].status,uncertain:resumed.rows[0].saveUncertain,attempt:resumed.rows[0].attempt,damaged,duplicates};
  });
  expect(result).toMatchObject({status:'interrupted',uncertain:true,damaged:true,duplicates:true,attempt:{price_cents:100,stars_price:50,rub_price_cents:10000}});
});
