import React, {useRef, useState} from "react";
import {Alert, Button, Card} from "@santi020k/lumen-react";
import {api, requestId} from "./api";

export type BusinessOffer = {months:number;period_days:number;discount_percent:number;rub:string|null;xtr:number|null};
export type SubscriptionPlan = {slug:string;name:string;prices:{rub:string|null;xtr:number|null};offers?:BusinessOffer[]};
const date = (value:string) => !value ? "без ограничения срока" : new Intl.DateTimeFormat("ru-RU", {dateStyle:"medium",timeStyle:"short",timeZone:"Europe/Minsk"}).format(new Date(value));

export function Subscriptions({plans, me, privateAvailable, busy, message, pay, refresh}: {
  plans:SubscriptionPlan[];me:any;privateAvailable:boolean;busy:boolean;message:string;
  pay(provider:"crypto"|"stars",months:number,offer?:"business"|"private_weekly"):void;refresh():Promise<void>;
}) {
  const [months,setMonths] = useState(1), [saving,setSaving] = useState(false), [error,setError] = useState("");
  const pending = useRef<{action:string;key:string}|null>(null), inFlight=useRef(false);
  const plan=plans.find(p=>p.slug==="business");
  const offers=plan?.offers || [{months:1,period_days:30,discount_percent:0,rub:plan?.prices.rub||null,xtr:plan?.prices.xtr||null}];
  const quote=offers.find(q=>q.months===months)||offers[0];
  const privateSub=me?.private_subscription;
  async function renewal(action:string) {
    if(inFlight.current)return;
    inFlight.current=true;setSaving(true);setError("");
    if(pending.current?.action!==action)pending.current={action,key:requestId()};
    try {
      await api(`/subscriptions/private/${action}`,{method:"POST",headers:{"Idempotency-Key":pending.current.key}});
      pending.current=null;await refresh();
    } catch(e){setError((e as Error).message)} finally {inFlight.current=false;setSaving(false)}
  }
  return <section className="subscriptions-page" aria-busy={busy||saving}>
    <div className="section-head"><div><span className="eyebrow">BUSINESS</span><h2>Подписка</h2></div></div>
    <p>{me?.access?.plan==="business"?`Business действует до ${date(me.access.ends_at)} (Минск).`:"Сейчас действует Free."}</p>
    {plan?<Card className="plan wet-panel"><h3>Business</h3><p>Все возможности Business. Выберите срок предоплаты.</p>
      <div className="subscription-periods" role="group" aria-label="Срок Business">{offers.map(q=><Button key={q.months} className={`button ${months===q.months?"acid":"ghost"}`} aria-pressed={months===q.months} disabled={busy} onClick={()=>setMonths(q.months)}>{q.months} мес.{q.discount_percent?` · −${q.discount_percent}%`:""}</Button>)}</div>
      <p><b>{quote.period_days} дней</b>{quote.discount_percent?` · скидка ${quote.discount_percent}%`:""}. {months===1?"Stars — с автопродлением, Crypto Pay — разовая оплата.":"Разовая оплата. После оплаты отключим прежнее месячное автопродление Stars."}</p>
      <div className="payment-options">
        {plan.prices.xtr&&quote.xtr&&<Button className="payment-option stars" disabled={busy||saving} onClick={()=>pay("stars",months)}><span>⭐</span><span><b>{quote.xtr} Stars</b><small>{quote.discount_percent?`Экономия ${plan.prices.xtr*months-quote.xtr} Stars`:"Telegram Stars"}</small></span></Button>}
        {plan.prices.rub&&quote.rub&&<Button className="payment-option crypto" disabled={busy||saving} onClick={()=>pay("crypto",months)}><span>💎</span><span><b>{quote.rub} ₽</b><small>{quote.discount_percent?`Экономия ${(Number(plan.prices.rub)*months-Number(quote.rub)).toFixed(2)} ₽`:"Crypto Pay · USDT или TON"}</small></span></Button>}
      </div>
    </Card>:<p role="status">Тарифы пока недоступны.</p>}
    {(privateAvailable||privateSub)&&<Card className="plan wet-panel private-plan"><span className="eyebrow">С НАСТРОЙКОЙ МЕНЕДЖЕРОМ</span><h3>Business+</h3><p className="private-price"><b>$15</b> / 7 дней</p><p>Все возможности Business. Менеджер настроит приветственного бота и приветственную цепочку — вам не нужно заниматься настройками. $15 за 7 дней, продление оплачивается вручную.</p>
      {privateSub&&<><p><b>{privateSub.status==="active"?"Действует":privateSub.status==="canceled"?"Продление отменено":privateSub.status==="past_due"?"Ожидает оплаты":"Закончилась"}</b> · оплачено до {date(privateSub.ends_at)} (Минск).</p>{privateSub.payment_check_pending&&<p role="status">Проверяем оплату. Статус провайдера пока недоступен.</p>}
      <p>Отмена прекращает напоминания. Оплаченный срок и отдельный Business сохраняются.</p></>}
      <div className="payment-options">{privateAvailable&&<Button className="button acid" disabled={busy||saving} onClick={()=>pay("crypto",1,"private_weekly")}>{privateSub?"Оплатить следующую неделю · $15":"Оплатить 7 дней · $15"}</Button>}
      {privateSub&&<Button className="button ghost" disabled={busy||saving} onClick={()=>void renewal(privateSub.renewal_enabled?"cancel":"resume")}>{saving?"Сохраняем…":privateSub.renewal_enabled?"Отменить продление":"Возобновить продление"}</Button>}</div>
      <a href="https://t.me/gramlymanager" target="_blank" rel="noreferrer">Написать менеджеру ↗</a>
    </Card>}
    {me?.stars_cancellation_status&&<Alert role="status">{me.stars_cancellation_status==="failed"?"Не удалось отключить прежнее автопродление Stars. Проверьте его в Telegram или обратитесь в поддержку.":"Отключаем прежнее месячное автопродление Stars. Оплаченный доступ уже сохранён."}</Alert>}
    {message&&<p className="payment-message" role="status">{message}</p>}{error&&<Alert role="alert" variant="destructive">{error}<Button className="button ghost" disabled={saving} onClick={()=>void (pending.current?renewal(pending.current.action):refresh().then(()=>setError("")).catch(e=>setError(e.message)))}>Повторить</Button></Alert>}
  </section>;
}
