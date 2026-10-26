import React, {useEffect, useRef, useState} from "react";
import {adminApi, requestId} from "./api";
import {AdminSectionPanel,AdminMetricCard} from "./admin-ui";
import {adminFormError} from "./admin-form";

type Operation = {id:string;owner_id:number;kind:string;status:string;amount:string;description:string;activation:string;error:string;created_at:string};
type Account = {balance:string;journal_balance:string;can_adjust:boolean;items:Operation[];has_more:boolean};
const kinds:Record<string,string> = {top_up:"Пополнение",subscription_charge:"Списание за подписку",service_charge:"Списание за услугу",admin_adjustment:"Корректировка",refund:"Возврат",reversal:"Компенсация"};
const states:Record<string,string> = {pending:"В обработке",succeeded:"Успешно",failed:"Неуспешно",reversed:"Отменено"};

export function AdminWallet({ownerId}:{ownerId?:number}) {
  const [owner,setOwner] = useState(ownerId ? String(ownerId) : "");
  const [data,setData] = useState<Account|null>(null), [incidents,setIncidents] = useState<Operation[]>([]);
  const [page,setPage] = useState(0), [filter,setFilter] = useState("all"), [error,setError] = useState("");
  const [amount,setAmount] = useState(""), [reason,setReason] = useState(""), [kind,setKind] = useState("admin_adjustment"), [original,setOriginal] = useState("");
  const [review,setReview] = useState(false), [busy,setBusy] = useState(false);
  const key = useRef(requestId());
  const currentOwner = useRef(owner); currentOwner.current=owner;
  const generation = useRef(0);
  const load = async () => {
    if (!/^[1-9][0-9]*$/.test(owner)) return;
    const current=++generation.current;
    setError("");
    try {const next=await adminApi<Account>(`/owners/${owner}/wallet?page=${page}&filter_by=${filter}`);if(current===generation.current&&owner===currentOwner.current)setData(next);}
    catch(e) {if(current===generation.current&&owner===currentOwner.current)setError((e as Error).message);}
  };
  useEffect(()=>{void load();setReview(false)},[owner,page,filter]);
  useEffect(()=>{if (!ownerId) adminApi<{items:Operation[]}>("/wallet/incidents").then(r=>setIncidents(r.items)).catch(e=>setError(e.message))},[ownerId]);
  const reset = () => {setReview(false);key.current=requestId()};
  const submit = async (event:React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!data||busy) return;
    const invalid=adminFormError(event.currentTarget);if(invalid){setError(invalid);return;}
    if (!review) {setReview(true);return;}
    setBusy(true);setError("");
    try {
      await adminApi(`/owners/${owner}/wallet/adjust`,{method:"POST",body:JSON.stringify({amount,reason,kind,original_id:original||null,expected_balance:data.balance,idempotency_key:key.current,confirmed:true})});
      setReview(false);setAmount("");setReason("");setOriginal("");key.current=requestId();await load();
    } catch(e) {setError((e as Error).message)} finally {setBusy(false)}
  };
  return <AdminSectionPanel className="wallet-panel" title="Баланс USDT" description="Внутренний баланс, операции и корректировки с аудитом.">
    {!ownerId && <><p>Случаи, требующие проверки администрации: {incidents.length}{incidents.length===100?"+":""}</p>{incidents.map(op=><button key={op.id} className="button ghost" onClick={()=>{setData(null);setOwner(String(op.owner_id));setPage(0);reset()}}>Пользователь №{op.owner_id} · {op.amount} USDT · {op.error}</button>)}</>}
    <label>ID пользователя<input value={owner} disabled={Boolean(ownerId)||busy} inputMode="numeric" onChange={e=>{setData(null);setOwner(e.target.value);setPage(0);reset()}}/></label>
    {error && <p role="alert">{error} <button type="button" onClick={()=>void load()}>Обновить</button></p>}
    {data && <><div className="studio-wallet-total"><AdminMetricCard label="Доступно" value={`${data.balance} USDT`} tone="brand"/><AdminMetricCard label="По журналу" value={`${data.journal_balance} USDT`} detail="Сумма подтверждённых записей"/></div>
      {data.balance!==data.journal_balance && <p role="alert">Остаток и журнал расходятся. Требуется проверка.</p>}
      <label>Операции<select value={filter} onChange={e=>{setFilter(e.target.value);setPage(0)}}><option value="all">Все</option><option value="topups">Пополнения</option><option value="charges">Списания</option></select></label>
      {data.items.map(op=><div className="audit-row" key={op.id}><b>{kinds[op.kind]} · {op.amount} USDT · {states[op.status]}</b><span>{new Date(op.created_at).toLocaleString()} · {op.description}</span><small>{op.id}{op.activation==="review"?" · передано на проверку":""}{op.error?` · ${op.error}`:""}</small></div>)}
      {!data.items.length && <p>Операций пока нет.</p>}
      <div className="pagination"><button disabled={!page} onClick={()=>setPage(page-1)}>Назад</button><span>{page+1}</span><button disabled={!data.has_more} onClick={()=>setPage(page+1)}>Дальше</button></div>
      {data.can_adjust && <form noValidate onSubmit={submit}><h4>Корректировка с аудитом</h4>
        <label>Тип<select value={kind} disabled={busy||review} onChange={e=>{setKind(e.target.value);reset()}}><option value="admin_adjustment">Корректировка</option><option value="refund">Возврат на баланс USDT</option><option value="reversal">Компенсация</option></select></label>
        {kind!=="admin_adjustment" && <p>Компенсация меняет внутренний баланс USDT и отключает автопродление оплаченной услуги. Доступ регулируется отдельно в разделе подписки. Внешний перевод не выполняется.</p>}
        {kind!=="admin_adjustment" && <label>UUID исходной операции<input required value={original} disabled={busy||review} onChange={e=>{setOriginal(e.target.value);reset()}}/></label>}
        <label>Изменение USDT (минус — уменьшить)<input required pattern="-?[0-9]+([.,][0-9]{1,2})?" value={amount} disabled={busy||review} onChange={e=>{setAmount(e.target.value.replace(",","."));reset()}}/></label>
        <label>Причина<textarea className="resize-none" required maxLength={500} value={reason} disabled={busy||review} onChange={e=>{setReason(e.target.value);reset()}}/></label>
        {review && <p role="status">Подтвердите изменение <b>{amount} USDT</b> для пользователя №{owner}. Текущий баланс {data.balance} USDT. Причина: {reason}</p>}
        <button className="button acid" disabled={busy}>{busy?"Применяем…":review?"Подтвердить корректировку":"Проверить корректировку"}</button>
        {review && <button type="button" disabled={busy} onClick={reset}>Вернуться к редактированию</button>}
      </form>}
    </>}
  </AdminSectionPanel>;
}
