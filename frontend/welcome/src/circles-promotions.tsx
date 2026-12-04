import React,{useEffect} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminSectionPanel,AdminSegmented,AdminStatus} from "./admin-ui";
import {Empty,ErrorNotice,Loading,useMutation,useResource} from "./partners/shared";
import {CircleEmoji,CircleSpan,CirclesRichField,richForm} from "./circles-rich-field";
import {DataTable,Metric,num,Pager,Provenance} from "./circles-workspace-ui";
import {updateUrl,useUrlState} from "./url-state";
import {date} from "./partners/api";

type Text={message:string;rich_text?:{message?:CircleSpan[]}};
type Config=Text&{id:number|null;version:number;title:string;enabled:boolean;notices_enabled:boolean;runtime_enabled:boolean;templates:Text[]};
type Rate={percent:number|null;numerator:number|null;denominator:number|null};
type Notice={campaign_id:number;sent:number|null;clicked:number|null;orders_paid:number|null;unknown:number|null;ctr:Rate;purchase_conversion:Rate};
type Report={source_at:string|null;collected_at:string|null;stale:boolean;complete:boolean;totals:Record<string,number>|null;
  notices:{items:Notice[];stale:boolean;coverage:{durable:boolean}};
  business:{stale:boolean;coverage:{financial:boolean;behavior:boolean};overview:{cohorts:Record<string,{conversion:Rate;repeat:Rate;immature:number;per_user:Record<string,string|null>}>};payments:{groups:{key:string;paid:number;rub_cents:number;usd_cents:number}[]}}};
type Gift={order_id:string;customer_id:number;status:string;title:string|null;created_at:string;issued_at:string|null};
const manual={refresh:"manual",retainOnAuthError:true} as const;
const labels:Record<string,string>={pending:"Подбираем",waiting:"Ожидает комплекта",issued:"Выдан",review:"На проверке"};
const when=(value:string|null)=>value?date(value):"Ещё нет снимка";

export default function CirclesPromotions({isTest,writable,canAnalytics,canContent,changed,guard}:{
  isTest:boolean;writable:boolean;canAnalytics:boolean;canContent:boolean;changed:(v:boolean)=>void;guard:(go:()=>void)=>void;
}){
  const [selected,setSelected]=useUrlState<string>("cp_view",canContent?"settings":"report");
  const view=canContent&&selected==="settings"?"settings":canAnalytics?(selected==="gifts"?"gifts":"report"):"settings";
  const options=[...(canContent?[{value:"settings",label:"Настройки"}]:[]),...(canAnalytics?[{value:"report",label:"Результаты"},{value:"gifts",label:"Подарки"}]:[])];
  return <>
    <AdminSectionPanel title="Новогодняя акция" description="Покупка комплекта автора → второй случайный комплект в подарок. Текущие цены, СБП первым, Stars скрыты. Акция действует до ручного выключения.">
      <AdminSegmented label="Раздел акции" value={view} items={options} onChange={value=>guard(()=>setSelected(value))}/>
    </AdminSectionPanel>
    {view==="settings"&&<Settings isTest={isTest} writable={writable} changed={changed} guard={guard}/>}
    {view==="report"&&canAnalytics&&<Results isTest={isTest}/>}
    {view==="gifts"&&canAnalytics&&<Gifts isTest={isTest} writable={writable}/>}
    <Provenance/>
  </>;
}

function Settings({isTest,writable,changed,guard}:{isTest:boolean;writable:boolean;changed:(v:boolean)=>void;guard:(go:()=>void)=>void}){
  const path=`/circles/promotions?is_test=${isTest}`;
  const config=useResource<Config>(path,true,false,manual);
  const emojis=useResource<CircleEmoji[]>(writable?"/circles/emoji":null,true,false,manual);
  const save=useMutation(true),data=config.data;
  useEffect(()=>()=>changed(false),[]);
  return <AdminSectionPanel title="Настройки акции" description="Выключение останавливает новые предложения и рекламу. Подарки по уже выставленным счетам остаются обязательством.">
    <div className="partners-actions"><Button variant="outline" onClick={()=>guard(config.reload)}>Обновить настройки</Button>{data&&<AdminStatus tone={data.enabled?"success":"neutral"}>{data.enabled?"Акция включена":"Акция выключена"}</AdminStatus>}</div>
    {config.error&&<ErrorNotice error={config.error} retry={()=>guard(config.reload)}/>}
    {!data?(!config.error&&<Loading/>):<form key={data.version} onChange={()=>changed(true)} onSubmit={async event=>{
      event.preventDefault();const form=new FormData(event.currentTarget);
      const body={version:data.version,title:String(form.get("title")),message:String(form.get("message")),rich_text:richForm(form,"message"),
        enabled:form.get("enabled")==="on",notices_enabled:form.get("notices_enabled")==="on",
        templates:data.templates.map((_,i)=>({message:String(form.get(`template_${i}`)),rich_text:{message:richForm(form,`template_${i}`)[`template_${i}`]}}))};
      const result=await save.run<Config>(path,body,"PUT");if(result){changed(false);config.reload();}
    }}>
      <fieldset disabled={!writable||save.busy} className="partners-form-grid">
        <label>Название акции<input name="title" required maxLength={128} defaultValue={data.title}/></label>
        <label><input type="checkbox" name="enabled" defaultChecked={data.enabled}/> Акция включена</label>
        <label><input type="checkbox" name="notices_enabled" defaultChecked={data.notices_enabled}/> Рассылка акции включена</label>
        {!data.runtime_enabled&&<p role="status">Обработчик ещё не включён в этой сборке. Можно сохранить выключенный черновик.</p>}
        <CirclesRichField name="message" label="Описание в боте" initial={data.message} formatting={data.rich_text?.message} catalog={emojis.data??[]} limit={1000} rows={4} dirty={changed}/>
        <p>Подарок — другой ещё не открытый полностью комплект из всего каталога. Категория может отличаться. Новые публикации автора автоматически в покупку не добавляются.</p>
        <h3>Напоминания об акции</h3>
        <p>Не чаще раза в 12 часов между попытками. После покупки по этой акции напоминания прекращаются. Общий рекламный лимит и пауза при недавней активности сохраняются.</p>
        {data.templates.map((template,i)=><CirclesRichField key={i} name={`template_${i}`} label={`Вариант уведомления ${i+1}`} initial={template.message} formatting={template.rich_text?.message} catalog={emojis.data??[]} limit={500} rows={3} dirty={changed}/>)}
        {writable&&<Button type="submit" disabled={save.busy}>{save.busy?"Сохраняем…":"Сохранить акцию"}</Button>}
      </fieldset>
      {save.error&&<ErrorNotice error={save.error}/>}
      {save.success&&<p role="status">Акция сохранена</p>}
    </form>}
    <Catalogue guard={guard}/>
    <Audit isTest={isTest}/>
  </AdminSectionPanel>;
}

function Results({isTest}:{isTest:boolean}){
  const [days,setDays]=useUrlState<string>("cp_days","7");
  const period=["7","30","90"].includes(days)?days:"7";
  const report=useResource<Report>(`/circles/promotions/report?is_test=${isTest}&days=${period}`,true,false,manual);
  useEffect(()=>{const timer=setInterval(()=>{if(!document.hidden)report.reload();},900000);return()=>clearInterval(timer);},[isTest,period]);
  const data=report.data,totals=data?.totals,known=Boolean(data&&!data.stale&&data.complete&&totals);
  const cohort=data?.business?.overview?.cohorts;
  const financial=Boolean(data?.business&&!data.business.stale&&data.business.coverage.financial);
  return <>
    <AdminSectionPanel title="Результаты акции" description="Календарные дни по Москве. Финансовые показатели — сохранённые заказы; подарок не является выручкой.">
      <div className="partners-actions"><label>Период<select value={period} onChange={e=>setDays(e.target.value)}>{[7,30,90].map(d=><option key={d} value={d}>{d} дней</option>)}</select></label><Button variant="outline" onClick={report.reload} disabled={report.busy}>Обновить отчёт</Button></div>
      {report.error&&<ErrorNotice error={report.error} retry={report.reload}/>}
      {!data?(!report.error&&<Loading/>):<>
        <p role="status">{data.stale?"Снимок устарел":data.complete?"Снимок обновлён":"Недостаточно данных"} · Источник: {when(data.source_at)} · сбор раз в 15 минут</p>
        <div className="ce-metrics"><Metric primary label="Покупки по акции" value={totals?.paid??0} known={known} detail="Подтверждённые денежные покупки комплектов"/>
          <Metric label="Подарки выданы" value={totals?.issued??0} known={known} detail="Однократные выдачи, без дополнительной выручки"/>
          <Metric label="Созданные заказы" value={totals?.created??0} known={known} detail="Создание заказа не означает успешное выставление счёта"/>
          <Metric label="Возвраты / сверка" value={totals?.refunds??0} known={known} detail="Возвраты разбираются отдельно, суммы ниже — до возвратов"/></div>
        <div className="ce-metrics"><Metric label="Оплачено, ₽" value={totals?num((totals.RUB??0)/100):null} known={known} detail="Базовая стоимость, без комиссии покупателя и до возвратов"/>
          <Metric label="Оплачено, USD" value={totals?num((totals.USD??0)/100):null} known={known} detail="USD отдельно от RUB, без сложения валют"/>
          <Metric label="Средний чек, ₽" value={totals?.paid_RUB?num((totals.RUB??0)/100/totals.paid_RUB):null} known={known} detail="Только RUB-заказы; USD и Stars не включаются"/>
          <Metric label="Комиссии покупателя, ₽" value={totals?.buyer_fee_known===totals?.paid&&!(totals?.USD)?num((totals?.buyer_fee_RUB??0)/100):null} known={known} detail="Только при полном подтверждённом покрытии кассой"/></div>
        <h3>Реферальный денежный учёт</h3><div className="ce-metrics">
          <Metric label="Начислено рефералам, USDT" value={totals?num((totals.commission_micro??0)/1000000):null} known={known&&Boolean(totals?.valuations)&&totals?.valuations===totals?.paid} detail="Из денежного реестра, по сохранённым курсам и действовавшей ставке"/>
          <Metric label="Доля Gramly, USDT" value={totals?num((totals.gramly_micro??0)/1000000):null} known={known&&Boolean(totals?.valuations)&&totals?.valuations===totals?.paid} detail="После реферальных начислений и корректировок, до расходов"/>
          <Metric label="Комиссии мерчанта, USDT" value={totals?num((totals.merchant_fee_micro??0)/1000000):null} known={known&&Boolean(totals?.valuations)&&totals?.valuations===totals?.paid&&!totals?.fees_unknown} detail="Только при полном подтверждённом покрытии комиссий"/>
          <Metric label="После известных комиссий, USDT" value={totals?num(((totals.gramly_micro??0)-(totals.merchant_fee_micro??0))/1000000):null} known={known&&Boolean(totals?.valuations)&&totals?.valuations===totals?.paid&&!totals?.fees_unknown} detail="Остальные расходы не учтены; это не чистая прибыль"/>
        </div><p>Если курс, комиссия или часть начислений ещё не подтверждены, суммы показаны как неизвестные.</p>
        <h3>Общая конверсия продукта</h3>
        <div className="ce-metrics"><Metric label="Первая покупка за 24 часа" value={cohort?.["24"]?.conversion.percent==null?null:`${num(cohort["24"].conversion.percent)}%`} known={financial} detail={`${num(cohort?.["24"]?.conversion.numerator)} из ${num(cohort?.["24"]?.conversion.denominator)} зрелых пользователей; это общая конверсия, не только акция`}/>
          <Metric label="Повторная за 7 дней" value={cohort?.["168"]?.repeat.percent==null?null:`${num(cohort["168"].repeat.percent)}%`} known={financial} detail={`Незрелых пользователей: ${num(cohort?.["168"]?.immature)}`}/>
          <Metric label="Оплачено на нового, ₽" value={cohort?.["24"]?.per_user.rub_cents?num(Number(cohort["24"].per_user.rub_cents)/100):null} known={financial} detail="Первые 24 часа зрелой когорты; USD и Stars не включаются"/>
          <Metric label="Покупки просмотров" value={data.business?.payments.groups.find(g=>g.key==="views")?.paid??0} known={financial} detail="Сопоставляйте с ростом комплектов, чтобы видеть замещение"/></div>
        <div className="ce-metrics"><Metric label="Средний чек, USD" value={totals?.paid_USD?num((totals.USD??0)/100/totals.paid_USD):null} known={known} detail="Только USD-заказы, отдельно от RUB"/><Metric label="Оплачено на нового, USD" value={cohort?.["24"]?.per_user.usd_cents?num(Number(cohort["24"].per_user.usd_cents)/100):null} known={financial} detail="Первые 24 часа зрелой когорты; отдельно от RUB"/></div><h3>Путь к предложению</h3><dl className="ce-totals">{[["Открытия акции","promotion_open"],["Открытия предложения","promotion_offer"],["Выбор способа оплаты","promotion_method"]].map(([label,key])=><div key={key}><dt>{label}</dt><dd>{known&&(data.business?.coverage.behavior||Boolean(totals?.[key]))?`${data.business?.coverage.behavior?"":"≥ "}${num(totals?.[key]??0)}`:"—"}</dd></div>)}</dl>
        <p>Здесь показан минимум фактически зарегистрированных действий. События поведения могут иметь пропуски; счётчики действий не являются уникальными пользователями. Рост дохода и причинный эффект акции не доказаны.</p>
        <h3>Уведомления акции</h3>{data.notices?.stale&&<p role="status">Снимок уведомлений устарел — показаны предыдущие данные.</p>}{!data.notices?.items.length?<Empty>Кампаний в подготовленном отчёте ещё нет.</Empty>:<DataTable label="Уведомления акции" head={["Кампания","Приняты Telegram","Переходы","CTR","Оплаты","Неизвестная доставка"]}>
          {data.notices.items.map(n=><tr key={n.campaign_id}><td>№{n.campaign_id}</td><td>{num(n.sent)}</td><td>{num(n.clicked)}</td><td>{n.ctr?.percent==null?"—":`${num(n.ctr.percent)}%`}</td><td>{num(n.orders_paid)}</td><td>{num(n.unknown)}</td></tr>)}</DataTable>}
        <p>Атрибуция — последний подтверждённый переход, оплата в течение 24 часов. Принято Telegram не означает прочтение. Начисления рефералам — 80/20 только с оплаченного комплекта; доля Gramly показана в реферальном реестре до расходов.</p>
      </>}
    </AdminSectionPanel>
  </>;
}

function Gifts({isTest,writable}:{isTest:boolean;writable:boolean}){
  const [page,setPage]=useUrlState<number>("cp_page",1);
  const resource=useResource<{items:Gift[];has_more:boolean}>(`/circles/promotions/gifts?is_test=${isTest}&page=${page}`,true,false,manual),mutation=useMutation(true);
  return <AdminSectionPanel title="Подарки и обязательства" description="Повторная обработка продолжает сохранённое обязательство. Уже выданные подарки и возвраты повторно не разыгрываются.">
    <Button variant="outline" onClick={resource.reload}>Обновить выдачи</Button>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}{mutation.error&&<ErrorNotice error={mutation.error}/>}
    {!resource.data?(!resource.error&&<Loading/>):!resource.data.items.length?<Empty>Здесь появятся подарки после покупок по акции.</Empty>:<DataTable label="Выдачи подарков" head={["Покупатель","Заказ","Подарок","Статус","Дата","Действия"]}>
      {resource.data.items.map(g=><tr key={g.order_id}><td>№{g.customer_id}</td><td><Button variant="ghost" onClick={()=>updateUrl({circles_tab:"Платежи",cw_order:g.order_id})}>{g.order_id.slice(0,8)}</Button></td><td>{g.title??"Ещё подбираем"}</td><td><AdminStatus tone={g.status==="issued"?"success":"warning"}>{labels[g.status]??g.status}</AdminStatus></td><td>{when(g.issued_at??g.created_at)}</td><td>{writable&&["pending","waiting"].includes(g.status)&&<Button variant="outline" disabled={mutation.busy} onClick={async()=>{if(await mutation.run(`/circles/promotions/gifts/${g.order_id}/retry?is_test=${isTest}`,{}))resource.reload();}}>Повторить обработку</Button>}</td></tr>)}
    </DataTable>}
    <Pager page={page} more={resource.data?.has_more} change={setPage}/>
  </AdminSectionPanel>;
}

function Catalogue({guard}:{guard:(go:()=>void)=>void}){
  const [page,setPage]=useUrlState<number>("cp_catalogue_page",1);
  const resource=useResource<{items:{id:number;name:string;rub_price_cents:number|null;price_cents:number|null}[];has_more:boolean}>(`/circles/promotions/catalogue?page=${page}`,true,false,manual);
  return <section aria-label="Комплекты по акции"><h3>Действующие цены комплектов</h3><p>Цены сохраняются. Доступность подарка проверяется отдельно для каждого покупателя.</p>
    <Button variant="outline" onClick={()=>guard(()=>updateUrl({circles_tab:"Кружки",circles_catalogue:"authors"}))}>Перейти к анкетам и ценам</Button>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.data?.items.length?<DataTable label="Цены комплектов" head={["Автор","Цена, ₽","Цена, USD"]}>{resource.data.items.map(a=><tr key={a.id}><td>{a.name}</td><td>{a.rub_price_cents==null?"—":num(a.rub_price_cents/100)}</td><td>{a.price_cents==null?"—":num(a.price_cents/100)}</td></tr>)}</DataTable>:resource.busy?<Loading/>:<Empty>Опубликованных комплектов пока нет.</Empty>}
    <Pager page={page} more={resource.data?.has_more} change={value=>guard(()=>setPage(value))}/>
  </section>;
}

function Audit({isTest}:{isTest:boolean}){
  const [before,setBefore]=useUrlState<string>("cp_audit_before","");
  const resource=useResource<{items:{id:number;actor:string;at:string;action:string}[];next_before:number|null}>(`/circles/promotions/audit?is_test=${isTest}${before?`&before_id=${before}`:""}`,true,false,manual);
  return <details><summary>Журнал изменений акции</summary><Button variant="outline" onClick={resource.reload}>Обновить журнал</Button>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.data?.items.length?<DataTable label="Изменения акции" head={["Дата","Администратор","Действие"]}>{resource.data.items.map(a=><tr key={a.id}><td>{when(a.at)}</td><td>{a.actor}</td><td>{a.action}</td></tr>)}</DataTable>:<p>В этой части журнала изменений акции нет.</p>}
    <Button variant="outline" disabled={!resource.data?.next_before} onClick={()=>setBefore(String(resource.data!.next_before))}>Более ранние изменения</Button>
  </details>;
}
