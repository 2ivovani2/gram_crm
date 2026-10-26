import {AdminDataToolbar,AdminMetricCard,AdminSectionPanel} from "./admin-ui";
import React,{useEffect,useRef,useState} from "react";
import {adminApi} from "./api";

type State={status:string;ends_at:string;renewal_enabled:boolean;payment_check_pending:boolean};
type Row={owner:{id:number;telegram_id:number;username:string;name:string};subscription:State;last_payment_id:number;manager_notification_status:string|null};
type Result={items:Row[];total:number;page:number;page_size:number;summary:Record<string,number>};
type Detail={subscription:State;payments:Array<{id:number;status:string;amount_usd:string;amount_rub:string;paid_at:string|null;created_at:string}>;notifications:Array<{id:number;status:string;recipient:string;created_at:string;sent_at:string|null;attempts:number}>};
const states:Record<string,string>={active:"Действует",canceled:"Отменена — доступ сохранён",past_due:"Ожидает оплаты",expired:"Закончилась"};
const notices:Record<string,string>={pending:"В очереди",processing:"Отправляется",retry:"Повторяем",sent:"Отправлено",failed:"Ошибка"};

export function AdminPrivateSubscriptions({formatDate,openInvoice}:{formatDate(value:string|null):string;openInvoice(id:number):void}) {
  const [q,setQ]=useState(""),[status,setStatus]=useState("all"),[page,setPage]=useState(1),[refresh,setRefresh]=useState(0);
  const [data,setData]=useState<Result|null>(null),[busy,setBusy]=useState(false),[error,setError]=useState("");
  const [selected,setSelected]=useState<Row|null>(null),[detail,setDetail]=useState<Detail|null>(null),[detailError,setDetailError]=useState("");
  const [detailRefresh,setDetailRefresh]=useState(0);const latest=useRef(0);
  useEffect(()=>{
    const controller=new AbortController(),generation=++latest.current;
    const timer=window.setTimeout(()=>{
      setBusy(true);setError("");
      adminApi<Result>(`/private-subscriptions?${new URLSearchParams({q,subscription_status:status,page:String(page),page_size:"25"})}`,{signal:controller.signal})
        .then(value=>{if(generation===latest.current)setData(value)})
        .catch(e=>{if(!controller.signal.aborted)setError((e as Error).message)})
        .finally(()=>{if(!controller.signal.aborted)setBusy(false)});
    },300);
    return()=>{window.clearTimeout(timer);controller.abort()};
  },[q,status,page,refresh]);
  useEffect(()=>{
    if(!selected)return;
    const controller=new AbortController();setDetail(null);setDetailError("");
    adminApi<Detail>(`/private-subscriptions/${selected.owner.id}`,{signal:controller.signal}).then(value=>{if(!controller.signal.aborted)setDetail(value)}).catch(e=>{if(!controller.signal.aborted)setDetailError((e as Error).message)});
    return()=>controller.abort();
  },[selected?.owner.id,detailRefresh]);
  return <section className="admin-private" aria-busy={busy}>
    <div className="invoice-summary"><AdminMetricCard label="Действуют" value={data?.summary.active??"—"} tone="brand"/><AdminMetricCard label="Ожидают оплаты" value={data?.summary.past_due??"—"}/><AdminMetricCard label="Отменены" value={data?((data.summary.canceled||0)+(data.summary.expired||0)):"—"}/></div>
    <p>Business+ · $15 за 7 дней · продление вручную · уведомления @gramlymanager</p>
    <AdminDataToolbar className="invoice-filters"><label>Поиск клиента<input value={q} placeholder="Имя, username или Telegram ID" onChange={e=>{setQ(e.target.value);setPage(1)}}/>{q&&<button className="button ghost" aria-label="Очистить поиск" onClick={()=>{setQ("");setPage(1)}}>Очистить</button>}</label><label>Статус<select value={status} onChange={e=>{setStatus(e.target.value);setPage(1)}}><option value="all">Все</option>{Object.entries(states).map(([key,label])=><option value={key} key={key}>{label}</option>)}</select></label><button className="button ghost" disabled={busy} onClick={()=>setRefresh(v=>v+1)}>Обновить</button></AdminDataToolbar>
    {busy&&<p role="status">Загружаем подписки…</p>}{error&&<div role="alert"><p>{error} Предыдущие данные сохранены.</p><button className="button ghost" onClick={()=>setRefresh(v=>v+1)}>Повторить</button></div>}
    {data&&<><p>Найдено: {data.total}. Страница показанных данных: {data.page}.</p><div className="admin-private-table"><table><thead><tr><th>Клиент</th><th>Статус</th><th>Оплачено до · Минск</th><th>Последняя оплата</th><th>Уведомление менеджеру</th></tr></thead><tbody>{data.items.map(row=><tr key={row.owner.id}><td><button className="button ghost" onClick={()=>setSelected(row)}>{row.owner.name||row.owner.username||row.owner.telegram_id}</button><small>{row.owner.username?`@${row.owner.username}`:""}</small></td><td>{states[row.subscription.status]}{row.subscription.payment_check_pending&&<small>Проверяем оплату</small>}</td><td>{formatDate(row.subscription.ends_at)}</td><td><button className="button ghost" onClick={()=>openInvoice(row.last_payment_id)}>№{row.last_payment_id} · $15</button></td><td>{row.manager_notification_status?notices[row.manager_notification_status]||row.manager_notification_status:"Нет сохранённого измерения"}</td></tr>)}</tbody></table></div>{!data.items.length&&!busy&&!error&&<p>{q||status!=="all"?"По этим условиям подписок нет.":"Подписок Business+ пока нет."}</p>}<div className="subscription-periods"><button className="button ghost" disabled={busy||page<=1} onClick={()=>setPage(p=>p-1)}>Назад</button><button className="button ghost" disabled={busy||page*25>=data.total} onClick={()=>setPage(p=>p+1)}>Далее</button></div></>}
    {selected&&<section className="drawer-card"><header><h3>{selected.owner.name||selected.owner.username||"Клиент"} · история Business+</h3><button className="button ghost" onClick={()=>setSelected(null)}>Закрыть детали</button></header>{detailError?<div role="alert">{detailError}<button className="button ghost" onClick={()=>setDetailRefresh(v=>v+1)}>Повторить</button></div>:!detail?<p role="status">Загружаем историю…</p>:<><h4>Последние оплаты</h4>{detail.payments.map(p=><p key={p.id}><button className="button ghost" onClick={()=>openInvoice(p.id)}>Инвойс №{p.id} · $15</button> · {p.status} · {formatDate(p.paid_at||p.created_at)} · учётный эквивалент {p.amount_rub} ₽</p>)}<h4>Последние уведомления</h4>{detail.notifications.map(n=><p key={n.id}>{n.recipient==="manager"?"Менеджер":"Клиент"} · {notices[n.status]||n.status} · {formatDate(n.sent_at||n.created_at)} · попыток {n.attempts}</p>)}</>}</section>}
  </section>;
}
