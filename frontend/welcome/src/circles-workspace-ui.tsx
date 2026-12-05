import React, {useEffect, useRef, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminDataToolbar, AdminMetricCard, AdminStatus} from "./admin-ui";
import {date} from "./partners/api";
import {useResource} from "./partners/shared";
import {updateUrl, useUrlState} from "./url-state";
import "./circles-workspace.css";

export type Rate={numerator:number;denominator:number;percent:number|null};
export type Values=Record<string,number>;
export type Coverage={financial:boolean;referrals?:boolean;behavior:boolean;prepared:boolean;holes:number;tracking_since?:string;partial_cutover_day?:boolean};
export type Report={source_at:string|null;collected_at?:string|null;stale:boolean;since:string;until:string;coverage:Coverage;
  overview:{unique_opens:number;random_users:number;repeat_random_users:number;started:number;active:number;totals:Values;series:({date:string}&Values)[];retention:Record<string,Rate>;
    cohorts:Record<string,{conversion:Rate;repeat:Rate;immature:number;per_user:Record<string,string|null>;funnel:number[]}>};
  referral_finance?:Values;
  payments:{summary:Values;groups:({key:string}&Values)[];payers:number;first_payers:number;repeat_payers:number;basis:string};
  content:({id:number;title:string;author:string;author_id:number;category:string}&Values)[];
  catalogue?:{authors:Values;clips:Values;categories:number}|null;
  reactions?:{likes:number;dislikes:number;rated_clips:number;clips:{id:number;title:string;author:string;likes:number;dislikes:number}[]}|null};
export const labels:Record<string,string>={telegram_stars:"Telegram Stars",crypto_pay:"Crypto Pay",cispay:"cisPay",bigpay:"BigPay24",hosted:"Касса не определена",
  sbp:"СБП",stars:"Stars",crypto:"Crypto Pay",cashcrypto:"Криптовалюта",stripe:"Международная карта",card:"Российская карта",
  paid:"Оплачен",refunded:"Возвращён",pending:"Ожидает оплаты",queued:"В очереди",creating:"Создаётся",checkout:"Подтверждается",expired:"Истёк",
  cancelled:"Отменён",failed:"Ошибка",dead:"Не доставлен",review:"На сверке",invoice_unknown:"Результат неизвестен",unknown:"Неизвестно",
  views:"Просмотры",reveals:"Раскрытия",clip:"Кружок",author:"Комплект автора"};
export const num=(v:number|null|undefined)=>v==null?"—":v.toLocaleString("ru-RU",{maximumFractionDigits:2});
export const percent=(r:Rate|undefined,reliable=true)=>reliable&&r?.percent!=null?`${num(r.percent)}%`:"—";
export const currencies=[["rub_cents","RUB",100],["usd_cents","USD",100],["stars","Stars",1]] as const;
export function Money({values,known=true}:{values:Partial<Record<"rub_cents"|"usd_cents"|"stars",number|string|null>>;known?:boolean}) {
  return <span className="cw-money">{currencies.map(([key,label,scale])=><span key={key}>{known&&values[key]!=null?num(Number(values[key])/scale):"—"} <small>{label}</small></span>)}</span>;
}
export function useWorkspaceQuery() {
  const [period]=useUrlState<string>("cw_period","since"),[since]=useUrlState<string>("cw_since",""),[until]=useUrlState<string>("cw_until","");
  const params=new URLSearchParams({period});
  if(period==="custom"){params.set("since",since);params.set("until",until);}
  return params.toString();
}
export function useWorkspace(isTest:boolean,extra="",enabled=true) {
  const query=useWorkspaceQuery();
  const resource=useResource<Report>(enabled?`/circles/analytics/workspace?is_test=${isTest}&${query}${extra}`:null,true,false,{refresh:"manual"});
  const last=useRef(Date.now());
  useEffect(()=>{last.current=Date.now();const refresh=()=>{if(enabled&&!document.hidden&&Date.now()-last.current>=900000){last.current=Date.now();resource.reload();}};
    const timer=setInterval(refresh,900000);document.addEventListener("visibilitychange",refresh);
    return()=>{clearInterval(timer);document.removeEventListener("visibilitychange",refresh);};},[query,isTest,extra,enabled]);
  return {...resource,data:resource.data?{...resource.data,stale:resource.data.stale||Boolean(resource.error)}:null};
}
export function useFilter(key:string,fallback="all") {
  const [value]=useUrlState(key,fallback);
  return [value,(next:string)=>updateUrl({[key]:next,cw_page:null,circles_referral_page:null})] as const;
}
export function SelectFilter({label,value,change,options}:{label:string;value:string;change:(v:string)=>void;options:[string,string][]}) {
  return <label>{label}<select aria-label={label} value={value} onChange={e=>change(e.target.value)}>{options.map(([v,name])=><option key={v} value={v}>{name}</option>)}</select></label>;
}
export function PeriodToolbar({children,reload,busy,sinceLabel="После переезда"}:{children?:React.ReactNode;reload?:()=>void;busy?:boolean;sinceLabel?:string}) {
  const [period,setPeriod]=useFilter("cw_period","since");
  const [since]=useUrlState<string>("cw_since",""),[until]=useUrlState<string>("cw_until","");
  const [from,setFrom]=useState(since),[to,setTo]=useState(until),[error,setError]=useState("");
  useEffect(()=>{setFrom(since);setTo(until);},[since,until]);
  return <div className="cw-period"><AdminDataToolbar label="Период и фильтры отчёта">
    <SelectFilter label="Период · Москва" value={period} change={value=>{setError("");if(value!=="custom")setPeriod(value);else updateUrl({cw_period:"custom",cw_since:since||new Date().toLocaleDateString("en-CA",{timeZone:"Europe/Moscow"}),cw_until:until||new Date().toLocaleDateString("en-CA",{timeZone:"Europe/Moscow"}),cw_page:null});}}
      options={[["since",sinceLabel],["today","Сегодня"],["yesterday","Вчера"],["7","7 дней"],["30","30 дней"],["90","90 дней"],["custom","Свой диапазон"]]}/>
    {period==="custom"&&<form noValidate className="cw-date-range" onSubmit={e=>{e.preventDefault();const days=(Date.parse(to)-Date.parse(from))/86400000;
      if(!from||!to||!Number.isFinite(days)||days<0||days>=90){setError("Укажите диапазон от 1 до 90 дней");return;}
      setError("");updateUrl({cw_since:from,cw_until:to,cw_page:null,circles_referral_page:null});}}>
      <label>С<input type="date" value={from} onChange={e=>setFrom(e.target.value)}/></label><label>По<input type="date" value={to} onChange={e=>setTo(e.target.value)}/></label>
      <Button variant="outline" type="submit">Применить</Button></form>}
    {children}{reload&&<Button variant="outline" disabled={busy} onClick={reload}>Обновить</Button>}
  </AdminDataToolbar>{error&&<p role="alert">{error}</p>}</div>;
}
export function CoverageNotice({data}:{data:Pick<Report,"source_at"|"collected_at"|"stale"|"coverage"|"since"|"until">}) {
  const financial=Boolean(data.coverage?.financial),behavior=Boolean(data.coverage?.behavior);
  return <div className="cw-freshness" role="status"><div><AdminStatus tone={data.stale?"warning":financial?"success":"warning"}>
    {data.stale?"Снимок устарел":financial?"Финансовые данные сверены":"Данные ещё сверяются"}</AdminStatus>
    <span>{data.collected_at?`Обновлено: ${date(data.collected_at)} · Москва`:data.source_at?`Самый ранний срез: ${date(data.source_at)} · Москва`:"Первый снимок ещё не готов"}</span></div>
    <small>{data.since} — {data.until} · обновление раз в 15 минут. {!behavior&&"Поведенческое покрытие неполное: точные конверсии и удержание не подтверждены."}</small>
    {data.collected_at&&data.source_at&&<small>Самый ранний срез периода: {date(data.source_at)} · Москва. Это время источника среза, а не последнего обновления отчёта.</small>}
  </div>;
}
/** Layout/pagination adapted from Ephraim Duncan's MIT Table05 through Gramly owners. */
export function DataTable({label,head,children}:{label:string;head:React.ReactNode[];children:React.ReactNode}) {
  return <div className="cw-table-scroll" tabIndex={0} role="region" aria-label={label}><table className="cw-table"><caption className="cw-sr">{label}</caption>
    <thead><tr>{head.map((item,i)=><th key={i} scope="col">{item}</th>)}</tr></thead><tbody>{children}</tbody></table></div>;
}
export function Pager({page,more,change,total}:{page:number;more?:boolean;change:(n:number)=>void;total?:number}) {
  return <div className="cw-pagination"><small>{total!=null?`Всего: ${num(total)} · `:""}Страница {num(page)}</small><div>
    <Button variant="outline" disabled={page<=1} onClick={()=>change(page-1)}>Назад</Button><Button variant="outline" disabled={!more} onClick={()=>change(page+1)}>Далее</Button></div></div>;
}
export function Metric({label,value,detail,known=true,primary=false}:{label:string;value:number|string|null|undefined;detail:string;known?:boolean;primary?:boolean}) {
  return <AdminMetricCard label={label} value={known?(typeof value==="number"?num(value):value??"—"):"—"} detail={detail} tone={primary?"brand":"neutral"}/>;
}
export function Provenance(){return <details className="cw-provenance"><summary>Об интерфейсе и источниках</summary><p>Компоненты 21st по MIT, адаптированные для Gramly: <a href="https://21st.dev/@aashirzayd/components/creator-dashboard" target="_blank" rel="noreferrer">Creator Dashboard · aashirzayd</a>, <a href="https://21st.dev/@ephraimduncan/components/table-05" target="_blank" rel="noreferrer">Data Table · Ephraim Duncan</a>. Числа получены из данных Gramly; демонстрационные расчёты не используются. <a href="/licenses/circles-21st.txt" target="_blank" rel="noreferrer">Лицензии и атрибуция</a>.</p></details>}
