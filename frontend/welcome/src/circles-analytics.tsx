import React, {useEffect,useId} from "react";
import {Button} from "@santi020k/lumen-react";
import {Area,AreaChart,CartesianGrid,ResponsiveContainer,Tooltip,XAxis,YAxis} from "recharts";
import {AdminSectionPanel,AdminSegmented} from "./admin-ui";
import {Empty,ErrorNotice,Loading,useResource} from "./partners/shared";
import {updateUrl,useUrlState} from "./url-state";
import {CoverageNotice,DataTable,labels,Metric,Money,num,percent,PeriodToolbar,Provenance,useWorkspace} from "./circles-workspace-ui";

/** Compact chart/metric hierarchy adapted from aashirzayd's MIT Creator Dashboard.
 * All seeded series, invented funnel ratios and number tweening have been removed. */
function Trend({rows}:{rows:{date:string;delivery?:number;trial?:number}[]}){
  const id=useId().replace(/:/g,"");
  return <AdminSectionPanel title="Доставки по дням" description="Подтверждение Telegram, без измерения воспроизведения на устройстве.">
    {!rows.length?<Empty>За период нет наблюдаемых событий.</Empty>:<><div className="cw-chart" role="img" aria-label="Доставленные и пробные кружки по московским дням">
      <ResponsiveContainer initialDimension={{width:320,height:240}}><AreaChart data={rows} margin={{left:0,right:12,top:12,bottom:0}}>
        <defs><linearGradient id={id} x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="var(--control-acid)" stopOpacity={0.35}/><stop offset="100%" stopColor="var(--control-acid)" stopOpacity={0}/></linearGradient></defs>
        <CartesianGrid vertical={false} stroke="var(--control-line)"/><XAxis dataKey="date" tickFormatter={v=>String(v).slice(5)} tickLine={false} axisLine={false} minTickGap={30}/>
        <YAxis width={38} tickLine={false} axisLine={false}/><Tooltip formatter={v=>num(Number(v))}/>
        <Area type="monotone" dataKey="delivery" name="Доставлено" stroke="var(--circles-chart-primary)" fill={`url(#${id})`} strokeWidth={2} isAnimationActive={false}/>
        <Area type="monotone" dataKey="trial" name="Пробные" stroke="var(--circles-chart-secondary)" fill="transparent" strokeWidth={2} isAnimationActive={false}/>
      </AreaChart></ResponsiveContainer></div><details className="cw-report-note"><summary>Данные графика таблицей</summary>
      <DataTable label="Доставки по дням" head={["Дата","Доставлено","Пробные"]}>{rows.map(r=><tr key={r.date}><th scope="row">{r.date}</th><td>{num(r.delivery||0)}</td><td>{num(r.trial||0)}</td></tr>)}</DataTable></details></>}
  </AdminSectionPanel>;
}
function Quality({isTest}:{isTest:boolean}){
  const resource=useResource<{data:{values:Record<string,number|null>;source_timestamps?:Record<string,number>};source_at:string;collected_at:string;stale:boolean}>(`/circles/analytics/quality?is_test=${isTest}`,true,false,{refresh:"manual"});
  useEffect(()=>{const timer=setInterval(()=>{if(!document.hidden)resource.reload();},900000);return()=>clearInterval(timer);},[isTest]);
  const data=resource.data,values=data?.data?.values||{};
  const stale=Boolean(resource.error)||!data||data.stale||!data.collected_at||Date.now()-Date.parse(data.collected_at)>1200000;
  const items:[[string,string,string],...([string,string,string])[]]=[["Кнопки · p50","callback_p50","callback_samples"],["Кнопки · p95","callback_p95","callback_samples"],["Видео · p50","video_p50","video_samples"],["Видео · p95","video_p95","video_samples"],["Первое видео · p95","cold_p95","cold_samples"],["Видео из кэша · p95","cached_p95","cached_samples"]];
  return <><div className="cw-view-actions"><Button variant="outline" onClick={resource.reload}>Обновить качество</Button></div>{resource.error&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.busy&&!data&&<Loading/>}<p className="cw-report-note">Окно Prometheus: последние 15 минут. Квантили — от 20 наблюдений. {stale?"Снимок отсутствует или устарел.":`Источник: ${data?.source_at||data?.collected_at}`}</p>
    <div className="cw-kpis">{items.map(([label,key,samples])=><Metric key={key} label={label} value={values[key]!=null?`${num(Number(values[key])*1000)} мс`:null}
      known={!stale&&Number(values[samples]||0)>=20} detail={`${num(values[samples])} наблюдений; отправка до подтверждения Telegram`}/>)}
      <Metric label="Ошибки отправки" value={values.errors} known={!stale} detail="За окно Prometheus, без старых накопленных ошибок"/>
      <Metric label="Возраст очереди" value={values.queue_age!=null?`${num(values.queue_age)} с`:null} known={!stale} detail="Самое старое ожидающее сообщение"/>
      <Metric label="Попадания в кэш" value={values.cache_hits} known={!stale} detail="Количество повторных отправок медиа из кэша"/>
    </div></>;
}
export default function CirclesAnalytics({isTest}:{isTest:boolean}){
  const [selected,setSelected]=useUrlState<string>("circles_analytics","overview");
  const section=selected==="activation"?"engagement":selected==="referrals"?"overview":["overview","engagement","content","quality"].includes(selected)?selected:"overview";
  const resource=useWorkspace(isTest,"&basis=paid"),data=resource.data,o=data?.overview;
  const reliable=Boolean(data?.coverage?.behavior&&!data?.stale),moneyKnown=Boolean(data?.coverage?.financial&&!data?.stale);
  const conversionKnown=Boolean(data?.coverage?.prepared&&moneyKnown);
  const cohort=o?.cohorts?.["24"],c7=o?.cohorts?.["168"],summary=data?.payments?.summary||{};
  return <div className="cw-page">
    <header className="cw-title"><div><h2>Пульс «Кружочков»</h2><p>Кто приходит, что смотрит и где покупает. Данные нового бота после переезда.</p></div></header>
    <AdminSegmented label="Экран аналитики" value={section} onChange={setSelected} items={[{value:"overview",label:"Обзор"},{value:"engagement",label:"Вовлечённость"},{value:"content",label:"Контент"},{value:"quality",label:"Качество"}]}/>
    {section!=="quality"&&<PeriodToolbar reload={resource.reload} busy={resource.busy}/>}
    {resource.error&&section!=="quality"&&<ErrorNotice error={resource.error} retry={resource.reload}/>}
    {resource.busy&&!data&&section!=="quality"&&<Loading/>}
    {data&&section!=="quality"&&<CoverageNotice data={data}/>}
    {o&&data&&section==="overview"&&<>
      <div className="cw-kpis"><Metric label="Начали новый бот" value={o.started} known={data.coverage.prepared&&!data.stale} detail="Уникальные первые обращения; повторный /start не добавляет пользователя" primary/>
        <Metric label="Активные пользователи" value={o.active} known={reliable} detail="Уникальные пользователи с принятым действием за период"/>
        <Metric label="Плательщики" value={data.payments.payers} known={moneyKnown} detail="Уникальные пользователи с подтверждённой оплатой в периоде"/>
        <Metric label="Первая оплата за 24 часа" value={percent(cohort?.conversion,conversionKnown)} detail={`${num(cohort?.conversion.numerator)} из ${num(cohort?.conversion.denominator)}; ещё наблюдаем ${num(cohort?.immature)}`}/></div>
      <div className="cw-split"><Trend rows={o.series}/><AdminSectionPanel title="Покупки за период" description="Дата подтверждённой оплаты. Возвращённые заказы исключены из номинала.">
        <div className="cw-kpis"><Metric label="Оплаченные заказы" value={summary.paid||0} known={moneyKnown} detail="Включая впоследствии возвращённые"/>
          <Metric label="Первые / повторные покупки" value={`${num(summary.first||0)} / ${num(summary.repeat||0)}`} known={moneyKnown} detail="По последовательности подтверждённых покупок в новом боте"/></div>
        <h3>Оплаченный номинал</h3><Money values={summary} known={moneyKnown}/>
        <p className="cw-report-note">Валюты не складываются. Ручные выдачи не входят в денежные показатели.</p>
        <Button variant="outline" onClick={()=>updateUrl({circles_tab:"Платежи",cw_basis:"paid"})}>Открыть платежи</Button>
      </AdminSectionPanel></div>
      <div className="cw-split"><AdminSectionPanel title="Путь к покупке · первые сутки" description="Последовательные события одной когорты. Покупки по другим путям входят в общую конверсию сверху.">
        {!reliable||!cohort?.conversion.denominator?<Empty>Недостаточно данных для подтверждённой воронки.</Empty>:<ol className="cw-funnel">{["Первый запуск","Пробный доставлен","Открыли магазин","Создан счёт","Оплатили"].map((label,i)=><li key={label}>
          <div><span>{label}</span><strong>{num(cohort.funnel[i])}</strong></div><div><i style={{width:`${100*(cohort.funnel[i]||0)/cohort.conversion.denominator}%`}}/></div></li>)}</ol>}
      </AdminSectionPanel><AdminSectionPanel title="На что смотреть дальше" description="Сравнение отражает наблюдения, а не доказанный эффект отдельных изменений.">
        <dl className="cw-detail-list"><div><dt>Повторная покупка за 7 дней</dt><dd>{percent(c7?.repeat,conversionKnown)}</dd></div>
          <div><dt>Вернулись на следующий день</dt><dd>{percent(o.retention.d1,reliable)}</dd></div><div><dt>Доставлено кружков</dt><dd>{reliable?num(o.totals.delivery||0):"—"}</dd></div></dl>
        <h3>Оплаты за 24 часа на начавшего бот</h3><Money values={cohort?.per_user||{}} known={conversionKnown}/>
        <p className="cw-report-note">Только завершённые суточные когорты: {num(cohort?.conversion.denominator)} пользователей.</p>
      </AdminSectionPanel></div>
    </>}
    {o&&data&&section==="engagement"&&<>
      <div className="cw-kpis">{[1,7,30].map(n=><Metric key={n} label={`Удержание D${n}`} value={percent(o.retention[`d${n}`],reliable)} detail={`${num(o.retention[`d${n}`]?.numerator)} вернулись из ${num(o.retention[`d${n}`]?.denominator)} зрелых пользователей; точный календарный день`}/>)}
        <Metric label="Доставки на активного" value={o.active?(o.totals.delivery||0)/o.active:null} known={reliable} detail="Доставленные кружки / уникальные активные пользователи"/></div>
      <div className="cw-kpis"><Metric label="Уникальные открытия" value={o.unique_opens} known={reliable} detail="Уникальные пары пользователь–кружок за период"/>
        <Metric label="Использовали случайный кружок" value={o.random_users} known={reliable} detail="Уникальные пользователи с принятой прокруткой"/>
        <Metric label="Крутили повторно" value={o.repeat_random_users} known={reliable} detail="Больше одной принятой прокрутки в периоде"/></div>
      <Trend rows={o.series}/><AdminSectionPanel title="Использование функций" description="Количество наблюдаемых действий за период; это не число уникальных людей и не завершённое воспроизведение.">
        <div className="cw-kpis">{[["Пробные кружки","trial_delivery"],["Запросы открытия","view"],["Подтвердили случайный","random_confirm"],["Принятые прокрутки","spin"],["Случайный доставлен","random_delivery"],["Нет нового контента","empty"],["Нажали лайк","like"],["Нажали дизлайк","dislike"]].map(([label,key])=><Metric key={key} label={label} value={o.totals[key]||0} known={reliable} detail="Принятые события, без повторных webhook"/>)}</div>
      </AdminSectionPanel>
    </>}
    {data&&section==="content"&&<>
      <div className="cw-kpis"><Metric label="Опубликованные кружки" value={data.catalogue?.clips.active} detail={`Неактивные: ${num(data.catalogue?.clips.inactive)} · текущее состояние каталога`}/>
        <Metric label="Опубликованные анкеты" value={data.catalogue?.authors.active} detail={`Неактивные: ${num(data.catalogue?.authors.inactive)} · текущее состояние каталога`}/>
        <Metric label="Лайки сейчас" value={data.reactions?.likes} detail="Последняя оценка каждого пользователя за всё время"/>
        <Metric label="Доля положительных оценок" value={data.reactions&&(data.reactions.likes+data.reactions.dislikes)>0?`${num(100*data.reactions.likes/(data.reactions.likes+data.reactions.dislikes))}%`:null} detail={`${num(data.reactions?.likes)} лайков · ${num(data.reactions?.dislikes)} дизлайков; все сохранённые оценки`}/></div>
      <AdminSectionPanel title="Контент за выбранный период" description="Доставки и нажатия реакций по московским дням; текущее число оценок показано отдельно сверху.">
        {!data.content.length?<Empty>Контентные события за период отсутствуют или ещё не собраны.</Empty>:<DataTable label="Востребованность кружков" head={["Кружок / автор","Доставки","Уникальные открытия","Лайки / дизлайки","Положительные"]}>
          {data.content.map(r=><tr key={r.id}><th scope="row"><a className="cw-link" href={`?section=GramlyPartners&circles_tab=${encodeURIComponent("Кружки")}&circles_catalogue=clips&cw_clip=${r.id}`}>{r.title||`Кружок №${r.id}`}</a><small>{r.author} · №{r.id}</small></th>
            <td>{num(r.delivery||0)}</td><td>{num(r.open||0)}</td><td>{num(r.like||0)} / {num(r.dislike||0)}</td><td>{r.like+r.dislike?`${num(100*r.like/(r.like+r.dislike))}%`:"—"}</td></tr>)}</DataTable>}
      </AdminSectionPanel>
      <AdminSectionPanel title="Лидеры по сохранённым оценкам" description="За всё время, включая прежние чаты и архивные кружки. Смена реакции заменяет предыдущую.">
        {!data.reactions?.clips.length?<Empty>Сохранённых оценок нет или снимок ещё не готов.</Empty>:<DataTable label="Сохранённые оценки" head={["Кружок","Автор","Лайки","Дизлайки"]}>{data.reactions.clips.map(r=><tr key={r.id}><th scope="row">{r.title||`№${r.id}`}</th><td>{r.author}</td><td>{num(r.likes)}</td><td>{num(r.dislikes)}</td></tr>)}</DataTable>}
      </AdminSectionPanel>
    </>}
    {section==="quality"&&<Quality isTest={isTest}/>}
    <Provenance/>
  </div>;
}
