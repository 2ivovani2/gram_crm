import React, {useEffect, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminSectionPanel, AdminSegmented} from "./admin-ui";
import {date} from "./partners/api";
import {Confirm, Empty, ErrorNotice, Loading, useMutation, useResource} from "./partners/shared";
import {useUrlState} from "./url-state";
import CirclesReferralRanking from "./circles-referral-ranking";
import {CoverageNotice,Metric,num,PeriodToolbar,useWorkspace} from "./circles-workspace-ui";

type Row = {id:string; customer_id?:number; username?:string; status?:string; revision?:number;
  valuation_pending?:boolean;
  available?:string; pending?:string; reserved?:string; paid?:string; debt?:string; earned?:string;
  balance?:string; amount?:string; network_fee?:string; address?:string; tx_hash?:string; reason?:string;
  kind?:string; at?:string; created_at?:string; actor?:string};
type Page = {items:Row[];has_more:boolean;page:number};
const states:Record<string,string>={requested:"Ожидает обработки",processing:"В обработке",review:"На сверке",
  paid:"Выплачено",rejected:"Отклонено",cancelled:"Отменено"};
const kinds:Record<string,string>={joined:"Приглашение",commission:"Начисление",available:"Доступно для вывода",
  refund:"Возврат",requested:"Резерв",paid:"Выплата",rejected:"Освобождение резерва",cancelled:"Отмена",audit:"Действие администратора"};

function PayoutDetail({id,isTest,close,updated,setDirty}:{id:string;isTest:boolean;close:()=>void;updated:()=>void;setDirty:(value:boolean)=>void}) {
  const resource=useResource<Row>(`/circles/referral-payouts/${id}?is_test=${isTest}`,true,false,{refresh:"manual"});
  const mutation=useMutation(true);
  const [action,setAction]=useState("take"),[reason,setReason]=useState(""),[tx,setTx]=useState(""),[fee,setFee]=useState("0");
  const [noTransfer,setNoTransfer]=useState(false),[confirm,setConfirm]=useState<Record<string,unknown>|null>(null);
  const row=resource.data;
  useEffect(()=>{setDirty(Boolean(reason||tx||fee!=="0"||noTransfer));return()=>setDirty(false)},[reason,tx,fee,noTransfer]);
  useEffect(()=>{if(row)setAction(row.status==="requested"?"take":row.status==="review"?"paid":"paid")},[row?.revision]);
  return <AdminSectionPanel title="Заявка на вывод" description="Перевод выполняется вручную. Подтверждение здесь фиксирует решение администратора; блокчейн автоматически не проверяется.">
    <Button variant="outline" onClick={close}>К списку заявок</Button>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.busy&&!row&&<Loading/>}
    {row&&<><dl className="circles-money-grid"><div><dt>Заявка</dt><dd>{row.id}</dd></div><div><dt>Получит пользователь</dt><dd>{row.amount} USDT</dd></div>
      <div><dt>Состояние</dt><dd>{states[row.status||""]}</dd></div><div><dt>Сеть</dt><dd>TRC20</dd></div></dl>
      <p>Адрес: <code style={{overflowWrap:"anywhere"}}>{row.address}</code></p>
      {row.tx_hash&&<p>Транзакция: <code style={{overflowWrap:"anywhere"}}>{row.tx_hash}</code></p>}
      {row.reason&&<p>Причина: {row.reason}</p>}
      {["requested","processing","review"].includes(row.status||"")&&<form noValidate onSubmit={event=>{
        event.preventDefault();
        if((action==="reject"||action==="review")&&reason.trim().length<3)return;
        if(action==="release"&&(!noTransfer||reason.trim().length<10))return;
        if(action==="paid"&&(!/^[a-fA-F0-9]{64}$/.test(tx)||!/^\d+(?:[.,]\d{1,6})?$/.test(fee)))return;
        setConfirm({action,revision:row.revision,is_test:isTest,reason,tx_hash:action==="paid"?tx:null,
          network_fee:fee.replace(",","."),no_transfer_confirmed:noTransfer});
      }}>
        <label>Действие<select value={action} onChange={event=>setAction(event.target.value)}>
          {row.status==="requested"?<><option value="take">Взять в работу</option><option value="reject">Отклонить</option></>:
            <><option value="paid">Подтвердить выплату</option>{row.status==="processing"?<option value="review">Отправить на сверку</option>:
              <option value="release">Снять резерв после сверки</option>}</>}
        </select></label>
        {action==="paid"&&<><label>Hash транзакции TRON<input value={tx} onChange={e=>setTx(e.target.value)} maxLength={64} autoComplete="off" required
          aria-invalid={Boolean(tx&&!/^[a-fA-F0-9]{64}$/.test(tx))}/></label>
          <label>Сетевая комиссия за счёт Gramly, USDT<input value={fee} onChange={e=>setFee(e.target.value)} inputMode="decimal" required
            aria-invalid={!/^\d+(?:[.,]\d{1,6})?$/.test(fee)}/></label>
          <p>Пользователь получает все {row.amount} USDT. Укажите фактическую комиссию отдельно.</p></>}
        {["reject","review","release"].includes(action)&&<><label>Причина<textarea value={reason} onChange={e=>setReason(e.target.value)} maxLength={512} required
          aria-describedby="referral-reason-help" aria-invalid={Boolean(reason&&reason.trim().length<(action==="release"?10:3))}/></label>
          <p id="referral-reason-help">Не менее {action==="release"?10:3} символов. Причина будет сохранена в истории заявки.</p></>}
        {action==="release"&&<label><input type="checkbox" checked={noTransfer} onChange={e=>setNoTransfer(e.target.checked)}/> Проверил: внешний перевод не выполнен, повторная отправка не ожидается</label>}
        {mutation.error&&<ErrorNotice error={mutation.error}/>}
        <div className="partners-actions"><Button type="submit" disabled={mutation.busy||action==="paid"&&(!/^[a-fA-F0-9]{64}$/.test(tx)||!/^\d+(?:[.,]\d{1,6})?$/.test(fee))||
          ["reject","review"].includes(action)&&reason.trim().length<3||action==="release"&&(!noTransfer||reason.trim().length<10)}>Продолжить</Button>
          <Button type="button" variant="outline" disabled={mutation.busy} onClick={resource.reload}>Обновить состояние</Button></div>
      </form>}
      {mutation.success&&<p role="status">Действие сохранено. Уведомление поставлено в очередь.</p>}
    </>}
    {confirm&&row&&<Confirm title="Подтвердите действие по выплате" busy={mutation.busy} onCancel={()=>setConfirm(null)}
      confirmLabel={String(confirm.action)==="paid"?"Подтвердить выплату":String(confirm.action)==="reject"?"Отклонить заявку":String(confirm.action)==="release"?"Снять резерв":"Подтвердить"}
      confirmVariant={["reject","release"].includes(String(confirm.action))?"destructive":"default"}
      onConfirm={async()=>{const result=await mutation.run(`/circles/referral-payouts/${id}/actions`,confirm);if(result){setConfirm(null);setReason("");setTx("");setFee("0");setNoTransfer(false);setDirty(false);resource.reload();updated();}}}>
      <p>Заявка {id}. Сумма {row.amount} USDT, сеть TRC20.</p><p>{String(confirm.action)==="paid"?`Подтвердить уже выполненный перевод ${String(confirm.tx_hash)}. Комиссия Gramly: ${String(confirm.network_fee)} USDT.`:
        String(confirm.action)==="release"?"Снять резерв после проверки отсутствия внешнего перевода.":String(confirm.action)==="reject"?"Отклонить заявку и вернуть сумму в доступный баланс.":"Изменить состояние заявки."}</p>
      {mutation.error&&<ErrorNotice error={mutation.error}/>}
    </Confirm>}
  </AdminSectionPanel>;
}

function ReferralFinance({isTest}:{isTest:boolean}) {
  const resource=useWorkspace(isTest),data=resource.data,m=data?.referral_finance||{};
  const known=Boolean(data?.coverage.referrals&&!data.stale);
  const value=(key:string)=>known?`${((m[key]||0)/1000000).toLocaleString("ru-RU",{maximumFractionDigits:6})} USDT`:"—";
  const costsComplete=known&&(m.valuations||0)>0&&!m.fees_unknown;
  return <div className="cw-page"><PeriodToolbar reload={resource.reload} busy={resource.busy}/>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}{resource.busy&&!data&&<Loading/>}{data&&<CoverageNotice data={data}/>}
    <p className="cw-report-note">{!known?"Реферальный денежный снимок ещё не готов или ожидает валютного расчёта. Неизвестные суммы не считаются нулевыми.":"Суммы взяты из сохранённого реестра начислений и корректировок."}</p>
    <div className="cw-kpis"><Metric label="Пригласившим" value={value("commission_micro")} detail="Начисления за вычетом корректировок возвратов; по ставке каждой покупки"/>
      <Metric label="Gramly до расходов" value={value("gramly_micro")} detail="20% по текущим условиям; без пригласившего — 100%" primary/>
      <Metric label="Выплачено за период" value={value("paid")} detail="Завершённые ручные выплаты, не резерв заявок"/>
      <Metric label="После известных расходов" value={known?`${num(((m.gramly_micro||0)-(m.merchant_fee_micro||0)-(m.network_fee_micro||0))/1000000)} USDT`:"—"}
        detail={costsComplete?"Учтены известные комиссии. Это не чистая прибыль":"Предварительный результат: расходы покрыты не полностью"}/></div>
    <AdminSectionPanel title="Расходы и возвраты" description="Сохранённые денежные события реферальной программы. Старые оплаты до её включения не пересчитываются.">
      <dl className="cw-detail-list">{[["Возвраты","refund_micro"],["Комиссия мерчанта","merchant_fee_micro"],["Сеть за счёт Gramly","network_fee_micro"]].map(([label,key])=><div key={key}><dt>{label}</dt><dd>{key==="merchant_fee_micro"&&!costsComplete?"Неизвестно":value(key)}</dd></div>)}</dl>
      <p className="cw-report-note">Оплат с неизвестной комиссией: {known?num(m.fees_unknown||0):"—"}. Актуальные резервы и обязательства каждого участника — во вкладке «Все кошельки»; заявки и решения — во «Выплатах».</p>
    </AdminSectionPanel>
  </div>;
}

export default function CirclesReferrals({isTest,canManage,guard,setDirty}:{isTest:boolean;canManage:boolean;guard:(go:()=>void)=>void;setDirty:(value:boolean)=>void}) {
  const [selected,setSelected]=useUrlState<string>("circles_referral_screen","ranking");
  const screen=["ranking","finance","participants","entries","payouts"].includes(selected)?selected:"ranking";
  const [page,setPage]=useUrlState<string>("circles_referral_page","1");
  const [status,setStatus]=useUrlState<string>("circles_referral_status","all");
  const [detail,setDetail]=useUrlState<string>("circles_referral_payout","");
  const [customer,setCustomer]=useUrlState<string>("circles_referral_customer","");
  const path=screen==="participants"?"/circles/referrals":screen==="entries"?"/circles/referrals/entries":"/circles/referral-payouts";
  const resource=useResource<Page>(["ranking","finance"].includes(screen)?null:`${path}?is_test=${isTest}&page=${/^\d+$/.test(page)?page:"1"}${screen==="payouts"?`&status=${encodeURIComponent(status)}`:""}${screen==="entries"&&/^\d+$/.test(customer)?`&customer_id=${customer}`:""}`,true,false,{refresh:"manual"});
  if(detail&&canManage)return <PayoutDetail key={detail} id={detail} isTest={isTest} close={()=>guard(()=>setDetail(""))} updated={resource.reload} setDirty={setDirty}/>;
  return <AdminSectionPanel title="Реферальная программа" description="80% — пригласившему, 20% — Gramly до расходов. Старые операции сохраняют прежние условия. Балансы и заявки актуальны; аналитические снимки обновляются отдельно раз в 15 минут.">
    <div className="partners-actions"><AdminSegmented label="Реферальный учёт" value={screen} items={[{value:"ranking",label:"Привлечение"},{value:"finance",label:"Финансы"},{value:"participants",label:"Все кошельки"},{value:"entries",label:"Начисления и история"},{value:"payouts",label:"Выплаты"}]}
      onChange={value=>guard(()=>{setSelected(value);setPage("1");})}/>{!["ranking","finance"].includes(screen)&&<Button variant="outline" onClick={resource.reload} disabled={resource.busy}>Обновить</Button>}</div>
    {screen==="finance"&&<ReferralFinance isTest={isTest}/>}
    {screen==="ranking"&&<CirclesReferralRanking isTest={isTest} history={id=>{setCustomer(id);setSelected("entries");setPage("1");}}/>}
    {screen==="payouts"&&<label>Статус заявки<select value={status} onChange={e=>{setStatus(e.target.value);setPage("1")}}><option value="all">Все</option>{Object.entries(states).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>}
    {screen==="entries"&&customer&&<Button variant="outline" onClick={()=>{setCustomer("");setPage("1")}}>Все участники</Button>}
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {!["ranking","finance"].includes(screen)&&resource.busy&&!resource.data&&<Loading/>}
    {!["ranking","finance"].includes(screen)&&(resource.data?.items.length?<div className="circles-table-scroll" tabIndex={0}><table><caption>{screen==="participants"?"Реферальные балансы USDT":screen==="payouts"?"Заявки на вывод USDT":"Денежный реестр USDT"}</caption>
      <thead><tr><th>{screen==="participants"?"Участник":"Запись"}</th>{screen==="participants"?<><th>Доступно</th><th>Ожидает</th><th>В заявках</th><th>Выплачено</th><th>Корректировка</th></>:
        screen==="payouts"?<><th>Сумма</th><th>Состояние</th><th>Дата</th></>:<><th>Действие</th><th>Ожидает</th><th>Баланс</th><th>Резерв</th><th>Выплачено</th><th>Дата</th></>}<th>Действия</th></tr></thead>
      <tbody>{resource.data.items.map(row=><tr key={row.id}><th scope="row">{screen==="participants"?`№${row.id}${row.username?` · @${row.username}`:""}`:row.id}</th>
        {screen==="participants"?<>{[row.available,row.pending,row.reserved,row.paid,row.debt].map((value,index)=><td key={index}>{value} USDT{index===1&&row.valuation_pending&&<small>Есть оплаты без валютного расчёта</small>}</td>)}</>:
        screen==="payouts"?<><td>{row.amount} USDT</td><td>{states[row.status||""]}</td><td>{row.created_at?date(row.created_at):"—"}</td></>:
        <><td>{kinds[row.kind||""]||row.kind}</td>{[row.pending,row.balance,row.reserved,row.paid].map((value,index)=><td key={index}>{value} USDT</td>)}<td>{row.at?date(row.at):"—"}</td></>}
        <td>{screen==="participants"?<Button variant="outline" onClick={()=>{setCustomer(String(row.id));setSelected("entries");setPage("1")}}>История</Button>:
          screen==="payouts"&&canManage?<Button variant="outline" onClick={()=>setDetail(String(row.id))}>Открыть заявку</Button>:"—"}</td>
      </tr>)}</tbody></table></div>:!resource.busy&&!resource.error&&<Empty>Операции появятся после запуска программы.</Empty>)}
    <div className="partners-actions">{Number(page)>1&&<Button variant="outline" onClick={()=>setPage(String(Number(page)-1))}>Назад</Button>}
      {resource.data?.has_more&&<Button variant="outline" onClick={()=>setPage(String(Number(page)+1))}>Далее</Button>}</div>
  </AdminSectionPanel>;
}
