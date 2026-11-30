import React, {useEffect, useId, useRef} from "react";
import {Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis} from "recharts";
import {Button} from "@santi020k/lumen-react";
import {AdminMetricCard, AdminSectionPanel, AdminSegmented} from "./admin-ui";
import {date} from "./partners/api";
import {Empty, ErrorNotice, Loading, useResource} from "./partners/shared";
import {useUrlState} from "./url-state";
import "./circles-analytics.css";

type Ratio = {numerator:number; denominator:number; percent:number|null};
type Cohort = {date:string; users:number; d1:Ratio|null; d7:Ratio|null; d30:Ratio|null};
type Rank = {id:string|number; delivery?:number; open?:number; like?:number; dislike?:number};
type Point = {date:string; active?:number; delivery?:number; trial?:number};
type Funnel = {key:string;users:number};
type Catalogue = {authors:{total:number;active:number;inactive:number};
  clips:{total:number;active:number;inactive:number;draft:number;archived:number;hidden_author:number};categories:number};
type Reactions = {likes:number;dislikes:number;rated_clips:number;clips:{id:number;title:string;author:string;likes:number;dislikes:number}[]};
type PaymentMoney = {currency:string;nominal:number;charged:number|null;customer_fee:number|null;merchant:number|null};
type PaymentBreakdown = {provider:string;method:string;attempts:number;invoices:number;paid:number;refunded:number;
  failed:number;review:number;conversion:number|null;confirmation_p50_seconds:number|null;
  confirmation_p95_seconds:number|null;confirmation_samples:number;money:PaymentMoney[]};
type Data = {
  period?:Record<string,number>;total?:Record<string,number>;valuation_pending?:boolean;costs_complete?:boolean;
  conversion?:{numerator:number;denominator:number;percent:string|null};
  liabilities_micro?:number;reserved_micro?:number;paid_micro?:number;debt_micro?:number;result_after_known_costs_micro?:number;
  catalogue?:Catalogue|null; reactions?:Reactions|null;
  new?:number; active?:number; first_delivery?:number; trial_views?:number; first_payers?:number; repeat_payers?:number;
  usd_cents?:number; rub_cents?:number; stars?:number; refund_usd_cents?:number; refund_rub_cents?:number; refund_stars?:number; manual_grants?:number; manual_views?:number;
  retention?:Record<string,Ratio>; previous?:{new:number;active:number}; series?:Point[];
  activation?:Funnel[]; checkout?:Funnel[]; method_shown?:Record<string,number>;
  by_provider?:{provider:string;orders:number}[]; by_product?:{kind:string;orders:number}[];
  payment_breakdown?:PaymentBreakdown[];
  trial_ranking?:{source_at:string;age_seconds:number}|null;
  trial_conversion?:{hours:number;cohort:number;funnel:Funnel[];revenue_per_new:Record<string,string|null>;refunded_orders:number;blocked_users:number}[];
  conversion_v2?:{version:number;tracking_since:string|null;cohorts:{hours:number;cohort:number;immature:number;
    purchase_conversion:Ratio;repeat_purchase_conversion:Ratio;stages:Funnel[];
    revenue_per_new:Record<string,string|null>;refunded_orders:number}[]};
  cohorts?:Cohort[]; totals?:Record<string,number>; clips?:Rank[]; authors?:Rank[]; categories?:Rank[];
  active_days_per_user?:number|null; deliveries_per_user?:number|null; random_users?:number; repeat_random_users?:number;
  values?:Record<string,number|null>; sample_sufficient?:boolean; sample_window_seconds?:number;
};
type Snapshot = {status:string;data:Data|null;collected_at:string|null;source_at?:string;stale?:boolean;coverage:{
  state:string;tracking_since?:string;financial_state?:string;period_complete?:boolean;comparison_complete?:boolean;holes?:{since:string;until:string}[];dropped?:number;oldest_pending?:string|null;
}};
const screens = [{value:"overview",label:"Обзор"},{value:"activation",label:"Активация и оплата"},
  {value:"content",label:"Удержание и контент"},{value:"quality",label:"Качество работы"},{value:"referrals",label:"Рефералы и финансы"}];
const numbers = new Intl.NumberFormat("ru-RU",{maximumFractionDigits:2});
const number = (value:number|null|undefined) => value == null ? "—" : numbers.format(value);
const names:Record<string,string> = {new:"Новые пользователи",delivery:"Первый доставленный кружок",trial_exhausted:"Пробные кружки использованы",
  trial_delivery:"Доставлен пробный кружок",trial_offer:"Доставлено предложение",trial_views_cta:"Нажали «Выбрать просмотры»",trial_like:"Поставили лайк пробному",trial_dislike:"Поставили дизлайк пробному",blocked:"Доставка запрещена Telegram",trial_cta:"Нажали «Все кружки автора»",
  shop:"Открыли магазин",method:"Выбрали способ",invoice:"Создан счёт",paid:"Подтверждена оплата",stars:"Telegram Stars",crypto:"Crypto Pay",sbp:"СБП",
  card:"Карта РФ",stripe:"Stripe",cashcrypto:"Криптовалюта",cispay:"cisPay",bigpay:"BigPay24",hosted:"Касса ещё не выбрана",
  telegram_stars:"Telegram Stars",crypto_pay:"Crypto Pay",views:"Просмотры",clip:"Кружок",author:"Комплект автора"};

function PaymentReport({rows,reliable}:{rows:PaymentBreakdown[]|undefined;reliable:boolean}) {
  const [provider,setProvider]=useUrlState<string>("circles_pay_provider","all");
  const [method,setMethod]=useUrlState<string>("circles_pay_method","all");
  const providers=[...new Set((rows||[]).map(r=>r.provider))];
  const methods=[...new Set((rows||[]).map(r=>r.method))];
  const filtered=(rows||[]).filter(r=>(provider==="all"||r.provider===provider)&&(method==="all"||r.method===method));
  const value=(v:number|null|undefined,suffix="")=>reliable&&v!=null?`${number(v)}${suffix}`:"—";
  const amounts=(row:PaymentBreakdown,key:"nominal"|"customer_fee"|"merchant")=>row.money.length ? row.money.map(m=><div key={m.currency}>{value(m[key]==null?null:m[key]!/(m.currency==="XTR"?1:100))} {m.currency==="XTR"?"Stars":m.currency}</div>) : "—";
  return <AdminSectionPanel title="Платежи по кассам и способам" description="Заказы, созданные в выбранном периоде по Москве. Ручные выдачи не входят в денежные показатели.">
    <div className="circles-payment-filters">
      <label>Касса<select value={provider} onChange={e=>setProvider(e.target.value)}><option value="all">Все кассы</option>{providers.map(p=><option key={p} value={p}>{names[p]||p}</option>)}</select></label>
      <label>Способ оплаты<select value={method} onChange={e=>setMethod(e.target.value)}><option value="all">Все способы</option>{methods.map(m=><option key={m} value={m}>{names[m]||m}</option>)}</select></label>
    </div>
    {!rows?<Empty>Снимок платежей через кассы ещё не готов.</Empty>:!filtered.length?<Empty>Платежей по выбранным фильтрам пока нет. Другие периоды и кассы могут содержать данные.</Empty>:
      <div className="circles-table-scroll" role="region" aria-label="Платежи по кассам" tabIndex={0}><table>
        <caption>Комиссии и поступления показываются только при наличии подтверждённых данных кассы. Оплаченная покупка может требовать проверки выдачи. Время — от запроса счёта до подтверждения сервисом; без такого времени показатель неизвестен.</caption>
        <thead><tr><th>Касса / способ</th><th>Попытки / счета</th><th>Оплаты / возвраты</th><th>Конверсия</th><th>Ошибки / на проверке</th><th>Номинал оплат</th><th>Комиссия покупателя</th><th>К получению</th><th>Подтверждение p50 / p95</th></tr></thead>
        <tbody>{filtered.map(row=><tr key={`${row.provider}:${row.method}`}><th scope="row">{names[row.provider]||row.provider}<br/>{names[row.method]||row.method}</th>
          <td>{value(row.attempts)} / {value(row.invoices)}</td><td>{value(row.paid)} / {value(row.refunded)}</td><td>{value(row.conversion,"%")}</td>
          <td>{value(row.failed)} / {value(row.review)}</td><td>{amounts(row,"nominal")}</td><td>{amounts(row,"customer_fee")}</td><td>{amounts(row,"merchant")}</td>
          <td>{value(row.confirmation_p50_seconds," с")} / {value(row.confirmation_p95_seconds," с")}<br/><small>{value(row.confirmation_samples)} наблюдений</small></td></tr>)}</tbody>
      </table></div>}
    <p>Конверсия — подтверждённые оплаты / созданные счета этой группы; пока есть незавершённые операции, результат неизвестен. Возвраты относятся к исходным заказам. Номинал оплат исключает возвраты. Время — до подтверждения оплаты системой; p50/p95 доступны от 20 наблюдений. Разные валюты не складываются.</p>
  </AdminSectionPanel>;
}

/** ChartContainer adapted from 21st @clevision/shadcn-studio-chart-component-01 (MIT). */
function ChartContainer({children,label}:{children:React.ReactElement;label:string}) {
  const id = "circles-chart-" + useId().replace(/[^a-zA-Z0-9_-]/g,"");
  return <div data-chart={id} className="circles-chart" role="group" aria-label={label}>
    <ResponsiveContainer initialDimension={{width:320,height:260}}>{children}</ResponsiveContainer>
  </div>;
}

function ReferralDashboard({data,reliable}:{data:Data;reliable:boolean}) {
  const m=data.period||{};
  const amount=(value:number|undefined)=>reliable&&value!=null?`${number(value/1000000)} USDT`:"—";
  const count=(key:string)=>reliable?number(m[key]||0):"—";
  const rows=data.series||[];
  return <>
    <p>Операции после запуска программы. Текущая ставка: 80% базовой стоимости пригласившему, 20% Gramly до расходов. Старые операции учитываются по сохранённым условиям. Покупки без пригласившего полностью относятся к Gramly.</p>
    {data.valuation_pending&&<p role="status">Есть оплаты, ожидающие валютного расчёта. Денежные показатели неполные.</p>}
    <div className="circles-kpi-grid">
      <AdminMetricCard label="Новые приглашённые" value={count("invited")} detail="Первый запуск по реферальной ссылке"/>
      <AdminMetricCard label="Первые оплаты рефералов" value={count("first_payers")} detail="Оплаты в периоде, включая приглашённых ранее"/>
      <AdminMetricCard label="Повторные оплаты" value={count("repeat_payments")} detail="Количество платежей, не пользователей"/>
      <AdminMetricCard label="Оплатили за первые 7 дней" value={reliable&&data.conversion?.percent!=null?`${number(Number(data.conversion.percent))}%`:"—"}
        detail={`Только зрелые когорты: ${data.conversion?.numerator||0} из ${data.conversion?.denominator||0}. Незрелые исключены.`}/>
      <AdminMetricCard label="Базовая стоимость покупок" value={amount(m.base_micro)} detail="Без комиссии покупателя, до возвратов"/>
      <AdminMetricCard label="Заработок рефереров" value={amount(m.commission_micro)} detail="За вычетом корректировок возвратов" tone="brand"/>
      <AdminMetricCard label="Доля Gramly до расходов" value={amount(m.gramly_micro)} detail="По условиям каждой операции; без пригласившего — 100%"/>
      <AdminMetricCard label="После известных расходов" value={amount(data.result_after_known_costs_micro)} detail={data.costs_complete?"Учтены известные комиссии; это не чистая прибыль":"Расходы покрыты частично; итог предварительный"}/>
    </div>
    <AdminSectionPanel title="Обязательства и выплаты" description="Накопительные суммы на время снимка. Резерв уже входит в обязательства; долг реферера не уменьшает суммы, причитающиеся другим людям.">
      <div className="circles-money-grid">{[["Обязательства",data.liabilities_micro],["Зарезервировано",data.reserved_micro],["Выплачено",data.paid_micro],["Корректировки к покрытию",data.debt_micro],
        ["Комиссии мерчанта за период",m.merchant_fee_micro],["Сеть за счёт Gramly",m.network_fee_micro],["Возвраты за период",m.refund_micro]].map(([label,value])=><div key={String(label)}><span>{label}</span><strong>{amount(value as number|undefined)}</strong></div>)}</div>
      <p>Неизвестные комиссии: {count("fees_unknown")} оплат. Заявок создано: {count("requested")}, выплачено: {count("paid_count")}, отклонено: {count("rejected")}.</p>
      <p>Исходные суммы после возвратов: {reliable?number((m.nominal_RUB||0)/100):"—"} RUB · {reliable?number((m.nominal_USD||0)/100):"—"} USD · {reliable?number(m.nominal_XTR||0):"—"} Stars. Это разные валюты, они не складываются.</p>
    </AdminSectionPanel>
    <AdminSectionPanel title="Распределение по дням" description="Дни по Москве. USDT рассчитаны по сохранённым курсам операций; внешнее воспроизведение и причинный эффект приглашений не измеряются.">
      {reliable&&rows.length?<><ChartContainer label="Заработок рефереров и доля Gramly в USDT"><BarChart data={rows} margin={{top:12,right:8,bottom:0,left:0}}>
        <CartesianGrid vertical={false} stroke="var(--control-line)"/><XAxis dataKey="date" tickFormatter={v=>String(v).slice(5)} tickLine={false}/>
        <YAxis tickFormatter={v=>number(Number(v)/1000000)} width={55}/><Tooltip formatter={v=>amount(Number(v))}/>
        <Bar dataKey="commission_micro" name="Реферерам" fill="var(--circles-chart-primary)" isAnimationActive={false}/>
        <Bar dataKey="gramly_micro" name="Gramly до расходов" fill="var(--circles-chart-secondary)" isAnimationActive={false}/>
      </BarChart></ChartContainer><details><summary>Данные графика таблицей</summary><div className="circles-table-scroll" tabIndex={0}><table>
        <thead><tr><th>Дата</th><th>Реферерам</th><th>Gramly до расходов</th></tr></thead><tbody>{rows.map(row=><tr key={row.date}><th scope="row">{row.date}</th>
          <td>{amount((row as unknown as Record<string,number>).commission_micro)}</td><td>{amount((row as unknown as Record<string,number>).gramly_micro)}</td></tr>)}</tbody>
      </table></div></details></>:<Empty>Снимок появится после обработки первых операций.</Empty>}
    </AdminSectionPanel>
  </>;
}

function Trend({rows}:{rows:Point[]}) {
  return <AdminSectionPanel title="Как пользуются ботом" description="Успешная доставка Telegram не означает просмотр видео на устройстве.">
    {!rows.length ? <Empty>Показатели появятся после первых событий.</Empty> : <>
      <ChartContainer label="Доставленные кружки и бесплатные открытия по дням">
        <BarChart data={rows} margin={{top:12,right:8,bottom:0,left:0}}>
          <CartesianGrid vertical={false} stroke="var(--control-line)"/>
          <XAxis dataKey="date" tickFormatter={value=>String(value).slice(5)} tickLine={false} axisLine={false}/>
          <YAxis allowDecimals={false} width={40} tickLine={false} axisLine={false}/>
          <Tooltip labelFormatter={value=>String(value)} contentStyle={{borderRadius:12,borderColor:"var(--control-line)"}}/>
          <Bar dataKey="delivery" name="Доставлено кружков" fill="var(--circles-chart-primary)" radius={[4,4,0,0]} isAnimationActive={false}/>
          <Bar dataKey="trial" name="Пробных кружков" fill="var(--circles-chart-secondary)" radius={[4,4,0,0]} isAnimationActive={false}/>
        </BarChart>
      </ChartContainer>
      <details className="circles-chart-table"><summary>Данные графика таблицей</summary><div className="circles-table-scroll" tabIndex={0}>
        <table><caption>Доставки и пробные кружки</caption><thead><tr><th>Дата</th><th>Доставлено</th><th>Пробные кружки</th></tr></thead>
          <tbody>{rows.map(row=><tr key={row.date}><th scope="row">{row.date}</th><td>{number(row.delivery||0)}</td><td>{number(row.trial||0)}</td></tr>)}</tbody></table>
      </div></details>
    </>}
  </AdminSectionPanel>;
}

function FunnelCard({title,rows,reliable,detail}:{title:string;rows:Funnel[];reliable:boolean;detail:string}) {
  const first=rows[0]?.users||0;
  return <AdminSectionPanel title={title} description={detail}>
    <ol className="circles-funnel">{rows.map(row=><li key={row.key}>
      <div><span>{names[row.key]||row.key}</span><strong>{number(row.users)}</strong></div>
      <div className="circles-funnel-track" aria-hidden="true"><span style={{width:`${first ? Math.min(100,100*row.users/first):0}%`}}/></div>
      <small>{reliable && first ? `${number(100*row.users/first)}% от первой ступени` : "Конверсия пока не подтверждена"}</small>
    </li>)}</ol>
  </AdminSectionPanel>;
}

function Ranking({title,rows,label}:{title:string;rows:Rank[];label:string}) {
  return <AdminSectionPanel title={title} description="Уникальные пары пользователь–кружок за период. Запрос показа и доставка считаются раздельно; реакции — нажатия.">
    {!rows.length ? <Empty>Данных по контенту пока нет.</Empty> : <div className="circles-table-scroll" tabIndex={0} role="region" aria-label={title}>
      <table><thead><tr><th>{label}</th><th>Доставлено</th><th>Уникальных открытий</th><th>Нажатия 👍</th><th>Нажатия 👎</th></tr></thead>
        <tbody>{rows.map(row=><tr key={row.id}><th scope="row">{label} {row.id}</th><td>{number(row.delivery||0)}</td><td>{number(row.open||0)}</td>
          <td>{number(row.like||0)}</td><td>{number(row.dislike||0)}</td></tr>)}</tbody></table>
    </div>}
  </AdminSectionPanel>;
}


function ConversionReport({data,reliable}:{data:Data["conversion_v2"];reliable:boolean}) {
  return <AdminSectionPanel title="Новый путь покупки · версия 2"
    description="Новые пользователи после включения обновления. Покупка учитывается по любому пути; действия ниже не являются последовательной воронкой.">
    {!data?.tracking_since?<Empty>Новая когорта ещё не накоплена. Конверсия пока неизвестна.</Empty>:<>
      <p>Начало наблюдения: {date(data.tracking_since)}. История до обновления не пересчитывается.</p>
      {data.cohorts.map(row=><section key={row.hours} aria-label={`Новая когорта · ${row.hours} часов`}>
        <h4>{row.hours===24?"Первые 24 часа":"Первые 7 дней"}</h4>
        <p>Полное окно: {number(row.cohort)} пользователей. Ещё наблюдаем: {number(row.immature)}.</p>
        {!row.cohort?<Empty>Когорта ещё не созрела; результат неизвестен.</Empty>:<>
          {!reliable&&<p role="status">Покрытие неполное или снимок устарел: конверсия и суммы не подтверждены. Ниже — только наблюдаемые действия.</p>}
          <div className="circles-kpi-grid">
            <AdminMetricCard label="Первая покупка" value={reliable&&row.purchase_conversion.percent!=null?`${number(row.purchase_conversion.percent)}%`:"—"}
              detail={`${number(row.purchase_conversion.numerator)} покупателей из ${number(row.cohort)}`}/>
            {row.hours===168&&<AdminMetricCard label="Повторная покупка за 7 дней"
              value={reliable&&row.repeat_purchase_conversion.percent!=null?`${number(row.repeat_purchase_conversion.percent)}%`:"—"}
              detail="Не менее двух подтверждённых покупок; знаменатель — все новые пользователи когорты"/>}
          </div>
          <div className="circles-money-grid">{[["RUB","rub_cents",100],["USD","usd_cents",100],["Stars","stars",1]].map(([label,key,scale])=><div key={String(key)}>
            <span>{label} / нового пользователя</span><strong>{reliable&&row.revenue_per_new[String(key)]!=null?number(Number(row.revenue_per_new[String(key)])/Number(scale)):"—"}</strong>
          </div>)}</div>
          <ul className="circles-breakdown">{row.stages.map(stage=><li key={stage.key}><span>{names[stage.key]||stage.key}</span><strong>{number(stage.users)}</strong></li>)}</ul>
          <p>Возвращённых заказов: {number(row.refunded_orders)}. Возвраты исключены из сумм; факт первоначальной покупки сохраняется. Валюты не складываются. Сравнение до и после не доказывает причинный эффект.</p>
        </>}
      </section>)}
    </>}
  </AdminSectionPanel>;
}

function CatalogueSummary({data}:{data:Catalogue|null|undefined}) {
  return <AdminSectionPanel title="Каталог сейчас" description="Общий каталог для реального и тестового учёта. Количество на момент сбора, независимо от выбранного периода.">
    <div className="circles-kpi-grid">
      <AdminMetricCard label="Всего кружков" value={number(data?.clips.total)} detail={`Активные: ${number(data?.clips.active)} · Неактивные: ${number(data?.clips.inactive)}`}/>
      <AdminMetricCard label="Всего анкет" value={number(data?.authors.total)} detail={`Активные: ${number(data?.authors.active)} · Неактивные: ${number(data?.authors.inactive)}`}/>
      <AdminMetricCard label="Категории" value={number(data?.categories)} detail="Все категории каталога"/>
    </div>
    <p>Активные анкеты опубликованы. Активные кружки опубликованы, не архивированы и относятся к опубликованной анкете.</p>
    <ul className="circles-breakdown">{([["Черновики кружков",data?.clips.draft],["В архиве",data?.clips.archived],
      ["Скрыты вместе с анкетой",data?.clips.hidden_author]] as const).map(([label,value])=><li key={label}><span>{label}</span><strong>{number(value)}</strong></li>)}</ul>
    {!data&&<p>Состояние каталога пока неизвестно. Нужен готовый снимок.</p>}
  </AdminSectionPanel>;
}

function CurrentReactions({data}:{data:Reactions|null|undefined}) {
  return <AdminSectionPanel title="Оценки кружков сейчас" description="Текущие оценки пользователей выбранного учёта за всё время, включая оценки до запуска аналитики. Смена реакции заменяет предыдущую; выбранный период не влияет.">
    <div className="circles-kpi-grid"><AdminMetricCard label="Лайки" value={number(data?.likes)}/>
      <AdminMetricCard label="Дизлайки" value={number(data?.dislikes)}/><AdminMetricCard label="Кружков с оценками" value={number(data?.rated_clips)}/></div>
    {!data ? <Empty>Текущие оценки пока неизвестны. Нужен готовый снимок.</Empty> : !data.clips.length ? <Empty>Оценок пока нет.</Empty> :
      <div className="circles-table-scroll" tabIndex={0} role="region" aria-label="Кружки по текущим лайкам">
        <table><caption>До 20 кружков по количеству текущих лайков, включая архивные</caption><thead><tr><th>Кружок</th><th>Анкета</th><th>Лайки</th><th>Дизлайки</th></tr></thead>
          <tbody>{data.clips.map(row=><tr key={row.id}><th scope="row">№{row.id}{row.title?` · ${row.title}`:""}</th><td>{row.author||"—"}</td><td>{number(row.likes)}</td><td>{number(row.dislikes)}</td></tr>)}</tbody></table>
      </div>}
  </AdminSectionPanel>;
}

export default function CirclesAnalytics({isTest}:{isTest:boolean}) {
  const [selected,setSelected]=useUrlState<string>("circles_analytics","overview");
  const section=screens.some(s=>s.value===selected)?selected:"overview";
  const [period,setPeriod]=useUrlState<string>("circles_period","7");
  const days=["7","30","90"].includes(period)?period:"7";
  const resource=useResource<Snapshot>(`/circles/analytics/${section}?days=${days}&is_test=${isTest}`,true,false,{refresh:"manual"});
  const lastRead=useRef(Date.now());
  useEffect(()=>{
    lastRead.current=Date.now();
    const refresh=()=>{if(!document.hidden&&Date.now()-lastRead.current>=900000){lastRead.current=Date.now();resource.reload();}};
    const timer=window.setInterval(refresh,900000);
    document.addEventListener("visibilitychange",refresh);
    return ()=>{window.clearInterval(timer);document.removeEventListener("visibilitychange",refresh);};
  },[section,days,isTest]);
  const snapshot=resource.data, data=snapshot?.data, coverage=snapshot?.coverage;
  const stale=!!snapshot&&(snapshot.stale||!!snapshot.collected_at&&Date.now()-Date.parse(snapshot.collected_at)>1200000);
  const complete=coverage?.state==="complete" && !stale && coverage.period_complete===true;
  const money=coverage?.financial_state==="complete"&&!stale;
  const ratesReliable=coverage?.state==="complete" && !stale;
  const ratio=(value:Ratio|null|undefined)=>ratesReliable && value?.percent!=null ? `${number(value.percent)}%` : "—";
  const difference=(current:number|undefined,prior:number|undefined)=>complete && coverage?.comparison_complete===true && current!=null && prior!=null ? `Предыдущий период: ${number(prior)} · изменение ${current-prior>0?"+":""}${number(current-prior)}` : "Сравнение появится после покрытия обоих периодов";
  return <section className="circles-analytics" aria-label="Аналитика Кружочков" aria-busy={resource.busy}>
    <div className="circles-insight-heading"><div><p className="circles-eyebrow">Пульс продукта</p><h3>От первого кружка до возвращения</h3>
      <p>Активация, покупки и контент — с видимым покрытием данных.</p></div>
      <Button variant="outline" disabled={resource.busy} onClick={resource.reload}>{resource.busy?"Обновляем…":"Обновить"}</Button></div>
    <div className="circles-insight-toolbar"><AdminSegmented label="Экран аналитики" value={section} onChange={setSelected} items={screens}/>
      {section!=="quality"&&<AdminSegmented selection="radio" label="Период аналитики" value={days} onChange={setPeriod} items={[7,30,90].map(n=>({value:String(n),label:`${n} дней`}))}/>}</div>
    <div className="circles-coverage" role="status"><span className={`circles-coverage-dot ${complete?"is-complete":""}`} aria-hidden="true"/>
      <div><strong>{stale?"Показан предыдущий снимок":complete?"Покрытие периода подтверждено":"Данные накапливаются"}</strong>
        <p>{snapshot?.collected_at?`Последнее обновление: ${date(snapshot.collected_at)} (Москва). `:"Первый снимок ещё не готов. "}Обновление раз в 15 минут.</p>
        {coverage?.tracking_since&&<p>Наблюдаем с {date(coverage.tracking_since)}. {coverage.holes?.length ? "В периоде есть пропуски; конверсии не подтверждены." : "Для D7 и D30 требуется зрелая когорта."}</p>}
      </div></div>
    {resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.busy&&!snapshot&&<Loading/>}
    {!resource.busy&&!data&&!resource.error&&<Empty>Сбор работает отдельно от бота. Здесь появится первый готовый снимок.</Empty>}
    {data&&section==="overview"&&<>
      <CatalogueSummary data={data.catalogue}/>
      <div className="circles-kpi-grid">
        <AdminMetricCard label="Новые пользователи" value={number(data.new)} detail={difference(data.new,data.previous?.new)} tone="brand"/>
        <AdminMetricCard label="Активные пользователи" value={number(data.active)} detail={difference(data.active,data.previous?.active)}/>
        <AdminMetricCard label="Первый кружок доставлен" value={number(data.first_delivery)} detail="Успешный ответ Telegram"/>
        <AdminMetricCard label="Пробные кружки" value={number(data.trial_views)} detail="Без случайного кружка"/>
        <AdminMetricCard label="Оплатили впервые" value={money?number(data.first_payers):"—"} detail={money?"Подтверждённые платежи":"Идёт сверка финансовой истории"}/>
        <AdminMetricCard label="Оплатили повторно" value={money?number(data.repeat_payers):"—"} detail="Пользователи с повторной оплатой в периоде"/>
        {[1,7,30].map(n=><AdminMetricCard key={n} label={`Возвращаемость D${n}`} value={ratio(data.retention?.[`d${n}`])}
          detail={data.retention?.[`d${n}`]?.denominator ? `Зрелая когорта: ${number(data.retention[`d${n}`].denominator)} пользователей` : "Когорта ещё не созрела"}/>)}
      </div><Trend rows={data.series||[]}/>
      <AdminSectionPanel title="Оплаты и ручные начисления" description="Валюты не пересчитываются. Ручные выдачи не считаются денежной выручкой.">
        <div className="circles-money-grid"><div><span>Покупки · без возвращённых заказов</span><strong>{money?number((data.usd_cents||0)/100):"—"} USD</strong></div>
          <div><span>Покупки через кассы</span><strong>{money&&data.rub_cents!=null?number(data.rub_cents/100):"—"} RUB</strong></div>
          <div><span>Telegram Stars · без возвращённых заказов</span><strong>{money?number(data.stars):"—"} Stars</strong></div>
          <div><span>Ручные выдачи</span><strong>{money?number(data.manual_grants):"—"}</strong><small>{money?number(data.manual_views):"—"} просмотров</small></div></div>
        <p>Возвращённые заказы, оплаченные в выбранном периоде: {money?number((data.refund_usd_cents||0)/100):"—"} USD / {money?number(data.refund_stars):"—"} Stars.</p>
      </AdminSectionPanel>
    </>}
    {data&&section==="activation"&&<>
      <ConversionReport data={data.conversion_v2} reliable={ratesReliable&&money}/>
      <PaymentReport rows={data.payment_breakdown} reliable={money}/>
      <p className="muted">Рейтинг для пробного кружка: {data.trial_ranking?`срез ${date(data.trial_ranking.source_at)} · возраст ${number(Math.round(data.trial_ranking.age_seconds/60))} мин`:"полный срез ещё не готов"}.</p>
      <div className="circles-insight-columns">{data.trial_conversion?.map(row=><FunnelCard key={row.hours}
        title={`Пробный кружок → покупка · ${row.hours===24?"24 часа":"7 дней"}`}
        rows={row.funnel} reliable={ratesReliable&&money&&row.cohort>0}
        detail="Только новые пользователи с новой политикой и полным окном наблюдения. Ступени последовательные; пропуски сбора ограничивают достоверность."/>)}</div>
      {data.trial_conversion?.map(row=><AdminSectionPanel key={row.hours} title={`Результат когорты · ${row.hours===24?"24 часа":"7 дней"}`}
        description="Оплаченный номинал за вычетом полных возвратов на нового пользователя. Валюты раздельно; комиссии и причинный эффект не оценены. Незрелые когорты не включены.">
        <div className="circles-money-grid">{[["RUB","rub_cents",100],["USD","usd_cents",100],["Stars","stars",1]].map(([label,key,scale])=><div key={String(key)}><span>{label} / нового пользователя</span><strong>{ratesReliable&&money&&row.revenue_per_new[String(key)]!=null?number(Number(row.revenue_per_new[String(key)])/Number(scale)):"—"}</strong></div>)}
          <div><span>Возвратов / блокировок бота</span><strong>{ratesReliable&&money&&row.cohort?`${number(row.refunded_orders)} / ${number(row.blocked_users)}`:"—"}</strong></div></div>
      </AdminSectionPanel>)}
      <div className="circles-insight-columns"><FunnelCard title="Первые 24 часа" rows={data.activation||[]} reliable={ratesReliable} detail="Только наблюдаемые новые пользователи, для которых завершились первые сутки."/>
        <FunnelCard title="От магазина до оплаты" rows={data.checkout||[]} reliable={ratesReliable&&money} detail="Окно 7 дней после первого открытия магазина; незрелые пользователи исключены."/></div>
      <AdminSectionPanel title="Способы и типы покупки" description="Количество открытий экрана выбранного способа, не уникальные пользователи. Оплаты через кассы подтверждаются отдельно.">
        <div className="circles-money-grid">{Object.entries(data.method_shown||{}).map(([key,value])=><div key={key}><span>{names[key]}</span><strong>{number(value)}</strong></div>)}</div>
        <ul className="circles-breakdown">{[...(data.by_provider||[]).map(r=>({label:names[r.provider],value:r.orders})),
          ...(data.by_product||[]).map(r=>({label:names[r.kind],value:r.orders}))].map(row=><li key={row.label}><span>{row.label}</span><strong>{money?number(row.value):"—"} оплат</strong></li>)}</ul>
      </AdminSectionPanel>
    </>}
    {data&&section==="content"&&<>
      <CurrentReactions data={data.reactions}/>
      <div className="circles-kpi-grid"><AdminMetricCard label="Активных дней на пользователя" value={number(data.active_days_per_user)}/>
        <AdminMetricCard label="Доставок на активного пользователя" value={number(data.deliveries_per_user)}/>
        <AdminMetricCard label="Каталог закончился" value={number(data.totals?.empty||0)} detail="Нет нового контента в выбранном сценарии"/>
        <AdminMetricCard label="Использовали случайный кружок" value={number(data.random_users)} detail={`Повторно: ${number(data.repeat_random_users)} пользователей`}/></div>
      <AdminSectionPanel title="Возвращаемость по когортам" description="День первого запуска по Москве. «—» означает незрелую когорту или неполное покрытие.">
        <div className="circles-table-scroll" tabIndex={0}><table><thead><tr><th>Когорта</th><th>Пользователей</th><th>D1</th><th>D7</th><th>D30</th></tr></thead>
          <tbody>{(data.cohorts||[]).map(row=><tr key={row.date}><th scope="row">{row.date}</th><td>{number(row.users)}</td>{(["d1","d7","d30"] as const).map(key=><td key={key}>{ratio(row[key])}</td>)}</tr>)}</tbody></table></div>
        {!data.cohorts?.length&&<Empty>Первые когорты появятся после запуска наблюдения.</Empty>}
      </AdminSectionPanel>
      <AdminSectionPanel title="Случайный кружок" description="Этапы использования фичи; результаты автомата не влияют на доступ.">
        <div className="circles-money-grid">{[["Подтверждения","random_confirm"],["Принятые прокрутки","spin"],["Доставленные результаты","random_delivery"]].map(([label,key])=><div key={key}><span>{label}</span><strong>{number(data.totals?.[key]||0)}</strong></div>)}</div>
      </AdminSectionPanel>
      <Ranking title="Популярные кружки" rows={data.clips||[]} label="Кружок №"/>
      <div className="circles-insight-columns"><Ranking title="Авторы" rows={data.authors||[]} label="Автор №"/><Ranking title="Категории" rows={data.categories||[]} label="Категория"/></div>
    </>}
    {data&&section==="quality"&&<>
      <p>Технический срез за последние 15 минут. Задержки показаны только при достаточной выборке соответствующего типа ответа.</p>
      <div className="circles-kpi-grid">{[["Кнопки · p50","callback_p50"],["Кнопки · p95","callback_p95"],["Видео · p50","video_p50"],["Видео · p95","video_p95"],
        ["Первая загрузка · p95","cold_p95"],["Видео из кэша · p95","cached_p95"]].map(([label,key])=>{
          const samples=data.values?.[key.split("_")[0]+"_samples"];
          const value=data.values?.[key];
          return <AdminMetricCard key={key} label={label} value={samples!=null&&samples>=20&&value!=null?`${number(value*1000)} мс`:"—"} detail={`Ответов: ${number(samples)} · требуется 20`}/>;
        })}</div>
      <AdminSectionPanel title="Доставка и очереди" description="Пустая серия не означает отсутствие ошибок. Время воспроизведения на устройстве не измеряется.">
        <div className="circles-money-grid">{[["Подтверждённые ответы","responses"],["Ошибки ответов","errors"],["Попадания в кэш","cache_hits"],["Возраст очереди, с","queue_age"]].map(([label,key])=><div key={key}><span>{label}</span><strong>{number(data.values?.[key])}</strong></div>)}</div>
      </AdminSectionPanel>
    </>}
    {data&&section==="referrals"&&<ReferralDashboard data={data} reliable={money&&!data.valuation_pending}/>}
  </section>;
}
