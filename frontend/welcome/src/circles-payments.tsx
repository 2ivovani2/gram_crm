import React,{useEffect,useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminSectionPanel,AdminStatus} from "./admin-ui";
import {date} from "./partners/api";
import {Empty,ErrorNotice,Loading,useResource} from "./partners/shared";
import {updateUrl,useUrlState} from "./url-state";
import {CoverageNotice,DataTable,labels,Metric,Money,num,Pager,PeriodToolbar,Provenance,SelectFilter,useFilter,useWorkspace,useWorkspaceQuery} from "./circles-workspace-ui";

type Order={id:string;customer_id:number;customer?:{name?:string;username?:string};kind:string;units:number;status:string;financial_status:string;
  created_at:string;paid_at:string|null;price_cents:number|null;stars_amount:number|null;gateway_amount:number|null;gateway_currency:string|null;
  gateway_method:string|null;provider:string;gateway_provider:string|null;gateway_status?:string;last_error_code:string|null;
  charged_amount:number|null;merchant_amount:number|null;merchant_currency:string|null;interface_bot_id?:number;
  events?:{status:string;observed_at:string;source_paid_at:string|null}[]};
type Page={items:Order[];has_more:boolean;page:number};
const money=(r:Order)=>r.gateway_amount!=null?`${num(r.gateway_amount/100)} ${r.gateway_currency}`:r.stars_amount!=null?`${num(r.stars_amount)} Stars`:r.price_cents!=null?`${num(r.price_cents/100)} USD`:"—";
function Detail({id,isTest,close}:{id:string;isTest:boolean;close:()=>void}){
  const res=useResource<Order>(`/circles/purchases/${encodeURIComponent(id)}?is_test=${isTest}`,true,false,{refresh:"manual"});
  const r=res.data;
  return <AdminSectionPanel title="Детали платежа" description="Сохранённые условия заказа и подтверждённые события. Просмотр не запускает сверку и не меняет доступ.">
    <Button variant="outline" onClick={close}>К платежам</Button>{res.error&&<ErrorNotice error={res.error} retry={res.reload}/>}{res.busy&&!r&&<Loading/>}
    {r&&<><dl className="cw-detail-list">{[["Заказ",r.id],["Покупатель",`№${r.customer_id}`],["Назначение",`${labels[r.kind]||r.kind} · ${num(r.units)}`],["Номинал",money(r)],
      ["Состояние заказа",labels[r.status]||r.status],["Финансовое состояние",labels[r.financial_status]||r.financial_status],
      ["Способ",labels[r.gateway_method||""]||labels[r.provider]||r.provider],["Касса",labels[r.gateway_provider||""]||labels[r.provider]||r.provider],
      ["Создан",date(r.created_at)],["Оплачен",r.paid_at?date(r.paid_at):"—"],["Сумма покупателя",r.charged_amount!=null?`${num(r.charged_amount/100)} ${r.gateway_currency}`:"Неизвестно"],
      ["Поступление мерчанту",r.merchant_amount!=null?`${num(r.merchant_amount/100)} ${r.merchant_currency}`:"Неизвестно"],["Код последней ошибки",r.last_error_code||"—"],["Бот заказа",r.interface_bot_id||"Историческая запись"]].map(([label,v])=><div key={label}><dt>{label}</dt><dd>{v}</dd></div>)}</dl>
      <h3>События кассы</h3>{!r.events?.length?<p className="cw-report-note">Отдельных событий кассы нет. Статус Crypto Pay и Stars берётся из финансового заказа.</p>:
        <DataTable label="События платежа" head={["Состояние","Получено системой","Время источника"]}>{r.events.map(e=><tr key={`${e.status}:${e.observed_at}`}><th scope="row">{labels[e.status]||e.status}</th><td>{date(e.observed_at)}</td><td>{e.source_paid_at?date(e.source_paid_at):"—"}</td></tr>)}</DataTable>}</>}
  </AdminSectionPanel>;
}
export default function CirclesPayments({isTest}:{isTest:boolean}){
  const query=useWorkspaceQuery();
  const [page,setPage]=useUrlState<number>("cw_page",1),[detail,setDetail]=useUrlState<string>("cw_order","");
  const [scope,setScope]=useFilter("cw_scope","current"),[basis,setBasis]=useFilter("cw_basis","created"),[group,setGroup]=useFilter("cw_group","day");
  const [provider,setProvider]=useFilter("cw_provider"),[method,setMethod]=useFilter("cw_method"),[currency,setCurrency]=useFilter("cw_currency"),[status,setStatus]=useFilter("cw_status"),[kind,setKind]=useFilter("cw_kind");
  const [customer,setCustomer]=useFilter("cw_customer",""),[inviter,setInviter]=useFilter("cw_inviter",""),[q,setQuery]=useFilter("cw_order_q","");
  const [input,setInput]=useState(q),[sort,setSort]=useFilter("cw_order_sort","recent");
  useEffect(()=>setInput(q),[q]);
  const filters=new URLSearchParams({scope,basis,group,provider,method,currency,status,kind,sort});
  if(customer)filters.set("customer",customer);if(inviter)filters.set("inviter",inviter);
  const extra=`&${filters}`;
  const report=useWorkspace(isTest,extra,scope==="current"),data=report.data;
  if(q)filters.set("q",q);
  const list=useResource<Page>(`/circles/purchases?workspace=true&is_test=${isTest}&${query}&${filters}&page=${page}`,true,false,{refresh:"manual"});
  const known=scope==="current"&&Boolean(data?.coverage.financial&&!data.stale)&&!q;
  const s=data?.payments.summary||{};
  const refresh=()=>{report.reload();list.reload();};
  const options=(keys:string[])=>[["all","Все"],...keys.map(key=>[key,labels[key]||key])] as [string,string][];
  if(detail)return <div className="cw-page"><Detail id={detail} isTest={isTest} close={()=>setDetail("")}/></div>;
  return <div className="cw-page"><header className="cw-title"><div><h2>Платежи</h2><p>Полный реестр заказов, способы оплаты и подтверждённые суммы.</p></div></header>
    <PeriodToolbar reload={refresh} busy={list.busy||report.busy} sinceLabel={scope==="all"?"Вся история":"После переезда"}><SelectFilter label="История" value={scope} change={setScope} options={[["current","Новый бот"],["all","Вся история · архив"]]}/>
      <SelectFilter label="Дата периода" value={basis} change={setBasis} options={[["created","Создание заказа"],["paid","Подтверждённая оплата"]]}/></PeriodToolbar>
    <div className="cw-kpis"><Metric label={basis==="paid"?"Заказы с датой оплаты":"Созданные счета"} value={basis==="paid"?s.paid||0:s.invoices||0} known={known} detail="С подтверждённым идентификатором счёта"/>
      <Metric label="Оплаченные заказы" value={s.paid||0} known={known} detail="Включая впоследствии возвращённые" primary/>
      <Metric label={basis==="paid"?"Возвращённые заказы":"Ожидают оплаты"} value={basis==="paid"?s.refunded||0:s.pending||0} known={known} detail={basis==="paid"?"Из заказов с датой оплаты в периоде":"Незавершённые заказы выбранной группы"}/>
      <Metric label="Счёт → оплата" value={s.invoices?`${num(100*(s.paid||0)/s.invoices)}%`:null} known={known&&basis==="created"} detail={basis==="paid"?"Конверсия доступна по дате создания заказа":`Предварительно · возвраты ${num(s.refunded||0)} · на сверке ${num(s.review||0)}`}/></div>
    <AdminSectionPanel title="Отбор платежей"><div className="cw-filters">
      <SelectFilter label="Касса" value={provider} change={setProvider} options={options(["cispay","bigpay","telegram_stars","crypto_pay"])}/>
      <SelectFilter label="Способ" value={method} change={setMethod} options={options(["sbp","stars","crypto","cashcrypto","stripe","card"])}/>
      <SelectFilter label="Статус" value={status} change={setStatus} options={options(["paid","pending","queued","creating","checkout","cancelled","expired","failed","refunded","review","invoice_unknown"])}/>
      <SelectFilter label="Валюта" value={currency} change={setCurrency} options={options(["RUB","USD","XTR"])}/>
      <SelectFilter label="Продукт" value={kind} change={setKind} options={options(["views","clip","author","reveals"])}/>
      <form noValidate onSubmit={e=>{e.preventDefault();setQuery(input.trim());}} className="cw-filters"><label>Номер заказа<input value={input} maxLength={64} onChange={e=>setInput(e.target.value)}/></label><Button variant="outline" type="submit">Найти</Button></form>
      <details><summary>Покупатель, пригласивший и сортировка</summary><div>
        <label>ID покупателя<input inputMode="numeric" value={customer} onChange={e=>{if(/^\d*$/.test(e.target.value))setCustomer(e.target.value);}}/></label>
        <label>ID пригласившего<input inputMode="numeric" value={inviter} onChange={e=>{if(/^\d*$/.test(e.target.value))setInviter(e.target.value);}}/></label>
        <SelectFilter label="Порядок" value={sort} change={setSort} options={[["recent","Сначала новые"],["oldest","Сначала старые"]]}/>
        <Button variant="outline" onClick={()=>updateUrl({cw_provider:null,cw_method:null,cw_currency:null,cw_status:null,cw_kind:null,cw_customer:null,cw_inviter:null,cw_order_q:null,cw_page:null})}>Сбросить фильтры</Button>
      </div></details></div></AdminSectionPanel>
    {report.error&&<ErrorNotice error={report.error} retry={report.reload}/>}
    {data&&<CoverageNotice data={data}/>}
    {scope==="all"&&<p role="status">Архив включает старого и нового бота. «Вся история» снимает ограничение по датам; остальные периоды фильтруют выбранную дату. Агрегаты нового бота здесь скрыты.</p>}
    <AdminSectionPanel title="Суммы и распределение" description="Итоги всех подходящих записей, а не текущей страницы. Ручные начисления исключены; валюты раздельно."
      actions={<SelectFilter label="Группировать" value={group} change={setGroup} options={[["day","По дням"],["provider","По кассам"],["method","По способам"],["kind","По продуктам"]]}/>}>
      <Money values={s} known={known}/>{!known?<p className="cw-report-note">Итоги недоступны для текущего архива, поиска по номеру или ещё не сверенного снимка.</p>:
        <DataTable label="Агрегация платежей" head={["Группа","Счета / оплаты","Ожидают / ошибки","Возвраты","Оплаченный номинал","Сумма покупателя","Комиссия покупателя","Поступление мерчанту"]}>{data?.payments.groups.map(r=><tr key={r.key}><th scope="row">{labels[r.key]||r.key}</th>
          <td>{num(r.invoices||0)} / {num(r.paid||0)}</td><td>{num(r.pending||0)} / {num(r.failed||0)}</td><td>{num(r.refunded||0)}</td><td><Money values={{rub_cents:r.rub_cents,usd_cents:r.usd_cents,stars:r.stars}}/></td><td><Money known={!r.charged_amount_unknown} values={{rub_cents:r.charged_amount_rub_cents,usd_cents:r.charged_amount_usd_cents,stars:r.charged_amount_stars}}/></td><td><Money known={!r.buyer_fee_unknown} values={{rub_cents:r.buyer_fee_rub_cents,usd_cents:r.buyer_fee_usd_cents,stars:r.buyer_fee_stars}}/></td><td><Money known={!r.merchant_amount_unknown} values={{rub_cents:r.merchant_amount_rub_cents,usd_cents:r.merchant_amount_usd_cents,stars:r.merchant_amount_stars}}/></td></tr>)}</DataTable>}
    </AdminSectionPanel>
    <AdminSectionPanel title="Все заказы" description="Актуальные записи, включая ошибки и отмены. Подробности — по номеру заказа.">
      {list.error&&<ErrorNotice error={list.error} retry={list.reload}/>}{list.busy&&!list.data&&<Loading/>}
      {list.data?.items.length?<DataTable label="Реестр платежей" head={["Заказ / покупатель","Покупка","Касса / способ","Номинал","Состояние","Создан / оплачен"]}>{list.data.items.map(r=><tr key={r.id}>
        <th scope="row"><Button variant="ghost" onClick={()=>setDetail(r.id)}>{r.id.slice(0,12)}</Button><small>{r.customer?.name||r.customer?.username||`№${r.customer_id}`} · №{r.customer_id}</small></th>
        <td>{labels[r.kind]||r.kind} · {num(r.units)}</td><td>{labels[r.gateway_provider||""]||labels[r.provider]||r.provider}<small>{labels[r.gateway_method||""]||labels[r.provider]||r.provider}</small></td>
        <td>{money(r)}</td><td><AdminStatus tone={r.status==="paid"?"success":["review","invoice_unknown"].includes(r.status)?"warning":"neutral"}>{labels[r.status]||r.status}</AdminStatus>{r.last_error_code&&<small>{r.last_error_code}</small>}</td>
        <td>{date(r.created_at)}<small>{r.paid_at?date(r.paid_at):["paid","refunded"].includes(r.financial_status)?"Время оплаты неизвестно":"Не оплачено"}</small></td></tr>)}</DataTable>:!list.busy&&!list.error&&<Empty>Нет заказов по выбранным фильтрам.</Empty>}
      <Pager page={page} more={list.data?.has_more} change={setPage}/>
    </AdminSectionPanel><Provenance/>
  </div>;
}
