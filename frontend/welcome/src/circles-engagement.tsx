import React, {useEffect, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {AdminSectionPanel, AdminSegmented, AdminStatus} from "./admin-ui";
import {Empty, ErrorNotice, Loading, useMutation, useResource} from "./partners/shared";
import {date} from "./partners/api";
import {useUrlState} from "./url-state";
import {CircleEmoji, CircleSpan, CirclesRichField, richForm} from "./circles-rich-field";
import {DataTable, Metric, Money, num, Pager, PeriodToolbar, useWorkspaceQuery} from "./circles-workspace-ui";

type Guard=(go:()=>void)=>void;
type Task={id:number;title:string;reward:number;published:boolean;revision:number;channel_id:number|null;channel_url:string|null;channel_title?:string;channel_check_status:string;channel_checked_at:string|null;is_test:boolean};
type Channel={channel_id:number;title:string;username?:string;admin_ready:boolean};
type Template={id:number;kind:string;message:string;rich_text?:{message?:CircleSpan[]};enabled:boolean};
type Policy={enabled:boolean;new_tasks:boolean;new_clips:boolean;recurring:boolean};
type CounterName="opens"|"checks"|"rewarded"|"issued_views"|"errors"|"eligible"|"queued"|"sending"|"sent"|"error"|"cancelled"|"unknown"|"clicked"|"task_completions"|"video_deliveries"|"orders_created"|"orders_paid"|"refunds"|"rub_cents"|"usd_cents"|"stars"|"immature"|"opted_out"|"delivery_unavailable"|"unknown_clicks";
type Counts=Partial<Record<CounterName,number|null>>;
type Ratio={numerator:number|null;denominator:number|null;percent:number|null};
type Report={source_at:string|null;collected_at:string|null;stale:boolean;since:string;until:string;coverage:{state:string;behavior:boolean;durable:boolean;reason?:string};summary:Counts;items:(Counts&{task_id?:number;campaign_id?:number;title?:string;channel_title?:string;kind?:string;ctr?:Ratio;purchase_conversion?:Ratio})[]};
const manual={refresh:"manual",retainOnAuthError:true} as const;
const when=(value:string|null|undefined)=>value?date(value):"Ещё не проверено";
const checkLabel=(value:string)=>({ready:"Бот — администратор",not_admin:"Нужны права администратора",unavailable:"Не удалось проверить доступ бота",unknown:"Канал не проверен"}[value]??"Канал не проверен");
const campaignLabel=(value:string)=>({task:"Новое задание",clip:"Новые кружки",recurring:"Повторное приглашение",clips:"Новые кружки",repeat:"Повторное приглашение",promotion:"Новогодняя акция"}[value]??value);

function EngagementReport({kind,isTest}:{kind:"tasks"|"notifications";isTest:boolean}){
  const query=useWorkspaceQuery();
  const [selected,setSelected]=useUrlState<string>(`ce_${kind}_report_item`,"");
  const report=useResource<Report>(`/circles/analytics/${kind}?is_test=${isTest}&${query}`,true,false,manual);
  useEffect(()=>{const timer=setInterval(()=>{if(!document.hidden)report.reload();},900000);return()=>clearInterval(timer);},[query,isTest]);
  const data=report.data,summary=data?.summary;
  const task=kind==="tasks";
  return <>
    <PeriodToolbar reload={report.reload} busy={report.busy} sinceLabel="После включения"/>
    {report.error&&<ErrorNotice error={report.error} retry={report.reload}/>}
    {!data?(!report.error&&<Loading/>):<>
      <div className="cw-freshness" role="status"><AdminStatus tone={data.stale?"warning":data.coverage?.state==="complete"?"success":"warning"}>
        {data.stale?"Снимок устарел":data.coverage?.state==="complete"?"Снимок обновлён":"Покрытие неполное"}</AdminStatus>
        <span>Источник: {when(data.source_at)} · обновление раз в 15 минут</span>
        <small>{data.since} — {data.until} · Москва. Пропуски не считаются нулевой активностью.</small></div>
      <div className="ce-metrics">
        {(task?[["Получили награду","rewarded","Уникальные пары пользователь–канал"],["Выдано просмотров","issued_views","Обычный баланс, не продажи"],["Открыли задания","opens","Уникальные пары пользователь–задание"],["Проверили подписку","checks","Уникальные пары пользователь–задание"]]:
          [["Приняты Telegram","sent","Подтверждена отправка, не прочтение"],["Уникальные переходы","clicked","Только подтверждённые отправки"],["Оплаченные заказы","orders_paid","Последний переход; оплата в течение 24 часов"],["Неизвестная доставка","unknown","Не повторяется автоматически"]]).map(([label,key,detail])=>
          <Metric key={key} label={label} value={summary?.[key as CounterName]} detail={detail} primary={key==="rewarded"||key==="sent"}/>)}
      </div>
      <AdminSectionPanel title={task?"Результаты заданий":"Эффективность кампаний"} description={task?"Текущая подписка не доказывает, что пользователь вступил благодаря заданию.":"Период — дата включения получателя в кампанию; показаны текущие результаты этой аудитории. Атрибуция — связь после перехода, не причинный рост продаж. Оплаты учитываются в течение 24 часов после перехода."}>
        {!data.items?.length?<Empty>Данные появятся после первого сбора. История до включения не восстанавливается.</Empty>:
          <DataTable label={task?"Аналитика заданий":"Аналитика уведомлений"} head={task?["Задание","Открыли","Проверили","Получили награду","Просмотров","Ошибки"]:["Кампания","Отправлено","Переходы","CTR","Оплаты","Конверсия в оплату","Суммы","Ещё наблюдаем"]}>
            {data.items.map((row,index)=><tr key={row.task_id??row.campaign_id??index}>
              <td><Button variant="outline" onClick={()=>setSelected(String(task?row.task_id:row.campaign_id))}>{task?(row.channel_title||row.title||`Задание №${row.task_id}`):`${campaignLabel(row.kind??"")} · №${row.campaign_id}`}</Button></td>
              {task?<>{["opens","checks","rewarded","issued_views","errors"].map(key=><td key={key}>{num(row[key as CounterName])}</td>)}</>:
                <><td>{num(row.sent)}</td><td>{num(row.clicked)}</td><td><RatioValue value={row.ctr}/></td><td>{num(row.orders_paid)}</td><td><RatioValue value={row.purchase_conversion}/></td>
                  <td><Money values={{rub_cents:row.rub_cents,usd_cents:row.usd_cents,stars:row.stars}}/></td><td>{num(row.immature)}</td></>}
            </tr>)}
          </DataTable>}
      </AdminSectionPanel>
      {!task&&<AdminSectionPanel title="Доставка и действия" description="Адресаты кампании — уже выбранная часть аудитории, а не вся база. Актуальная доступность проверяется перед отправкой; отмены показаны отдельно. Ошибка доставки не равна добровольной блокировке. Суммы валют не складываются.">
        <dl className="ce-totals">{[["Адресаты кампании","eligible"],["В очереди","queued"],["Отправляются","sending"],["Ошибки","error"],["Отменены","cancelled"],["Отключения рекламы · история","opted_out"],["Доставка недоступна","delivery_unavailable"],["Клики при неизвестной доставке","unknown_clicks"],["Выполненные задания","task_completions"],["Доставленные кружки","video_deliveries"],["Созданные заказы","orders_created"],["Возвраты","refunds"]].map(([label,key])=><div key={key}><dt>{label}</dt><dd>{num(summary?.[key as CounterName])}</dd></div>)}</dl>
      </AdminSectionPanel>}
      {selected&&<><Button variant="outline" onClick={()=>setSelected("")}>Закрыть подробности</Button>{task?<TaskClaims id={Number(selected)} isTest={isTest}/>:<CampaignRecipients id={Number(selected)} isTest={isTest}/>}</>}
    </>}
  </>;
}

function RatioValue({value}:{value?:Ratio}){
  return value?.percent==null?<>—</>:<>{num(value.percent)}%<small>{num(value.numerator)} из {num(value.denominator)}</small></>;
}

function TaskEditor({task,isTest,writable,changed,saved,cancel}:{task:Task|null;isTest:boolean;writable:boolean;changed:(v:boolean)=>void;saved:()=>void;cancel:()=>void}){
  const [link,setLink]=useState(task?.channel_url??""),[channel,setChannel]=useState(String(task?.channel_id??""));
  const [reward,setReward]=useState(String(task?.reward??1)),[active,setActive]=useState(task?.published??false);
  const [checked,setChecked]=useState<{title?:string;channel_check_status:string;channel_checked_at?:string}|null>(task?{title:task.title,channel_check_status:task.channel_check_status,channel_checked_at:task.channel_checked_at??undefined}:null);
  const registry=useResource<{items:Channel[]}>(`/circles/task-channels?is_test=${isTest}`,true,false,manual),mutation=useMutation(true);
  const payload=()=>({channel_url:link.trim(),channel_id:channel?Number(channel):undefined,is_test:isTest});
  return <AdminSectionPanel title={task?"Настройки задания":"Новое задание"} description="Награда выдаётся один раз за канал. Изменение количества просмотров действует только для новых выполнений; уже выданные просмотры сохраняются.">
    <form className="partners-form" onChange={()=>changed(true)} onSubmit={async event=>{event.preventDefault();if(!event.currentTarget.reportValidity())return;
      const result=await mutation.run(task?`/circles/tasks/${task.id}`:"/circles/tasks",{...payload(),title:checked?.title||task?.title||"Подписка на канал",kind:"channel",target:1,reward_kind:"views",reward:Number(reward),published:active,revision:task?.revision},task?"PUT":"POST");
      if(result){changed(false);saved();}}}>
      <fieldset disabled={!writable||mutation.busy}>
        <label>Ссылка на канал<input required value={link} maxLength={512} placeholder="https://t.me/channel или https://t.me/+…" readOnly={Boolean(task)} onChange={e=>{setLink(e.target.value);setChecked(null);}}/></label>
        {!task&&<><label>Закрытый канал<select value={channel} onChange={e=>{setChannel(e.target.value);setChecked(null);}}><option value="">Определить по публичной ссылке / указать ID ниже</option>{registry.data?.items.map(c=><option key={c.channel_id} value={c.channel_id}>{c.title}{c.admin_ready?"":" · нужны права"}</option>)}</select></label>
          <label>ID закрытого канала<input inputMode="numeric" value={channel} placeholder="−100… · нужен только для закрытого канала" onChange={e=>{setChannel(e.target.value);setChecked(null);}}/></label>
          <small>Для закрытого канала выберите канал, куда добавлен бот, или введите его ID. Пригласительная ссылка должна вести в выбранный канал.</small></>}
        <label>Бесплатных просмотров<input required autoFocus={Boolean(task)} type="number" min="1" max="10000" step="1" value={reward} onChange={e=>setReward(e.target.value)}/></label>
        <label><input type="checkbox" checked={active} onChange={e=>setActive(e.target.checked)}/> Задание включено</label>
        <div className="partners-actions"><Button type="button" variant="outline" disabled={!link.trim()} onClick={async()=>{const result=await mutation.run<{title:string;channel_check_status:string;channel_checked_at:string}>("/circles/tasks/check-channel",payload());if(result)setChecked(result);}}>Проверить канал</Button><Button type="submit">Сохранить задание</Button></div>
      </fieldset>
      {checked&&<div role="status"><AdminStatus tone={checked.channel_check_status==="ready"?"success":"warning"}>{checkLabel(checked.channel_check_status)}</AdminStatus><p>{checked.title} · {when(checked.channel_checked_at)}</p>{["not_admin","unavailable"].includes(checked.channel_check_status)&&<p>Проверьте ссылку и ID канала, добавьте @Cruglashikbot администратором, затем повторите проверку.</p>}</div>}
      {mutation.error&&<ErrorNotice error={mutation.error}/>}
      {registry.error&&<ErrorNotice error={registry.error} retry={registry.reload}/>}
      <Button variant="outline" type="button" onClick={cancel}>К заданиям</Button>
    </form>
  </AdminSectionPanel>;
}

function TaskClaims({id,isTest}:{id:number;isTest:boolean}){
  const [page,setPage]=useUrlState<number>("ce_claims_page",1),claims=useResource<{items:{customer_id:number;name?:string;telegram_id?:number;claimed_at:string;reward:number}[];has_more:boolean}>(`/circles/tasks/${id}/claims?page=${page}&is_test=${isTest}`,true,false,manual);
  return <AdminSectionPanel title="Полученные награды">
    {claims.error&&<ErrorNotice error={claims.error} retry={claims.reload}/>}
    {!claims.data?!claims.error&&<Loading/>:!claims.data.items.length?<Empty>Пока никто не получил награду.</Empty>:<><DataTable label="Выполнения задания" head={["Пользователь","Начислено просмотров","Дата"]}>{claims.data.items.map(c=><tr key={c.customer_id}><td>{c.name||`Пользователь №${c.customer_id}`}</td><td>{num(c.reward)}</td><td>{when(c.claimed_at)}</td></tr>)}</DataTable><Pager page={page} more={claims.data.has_more} change={setPage}/></>}
  </AdminSectionPanel>;
}

function CampaignRecipients({id,isTest}:{id:number;isTest:boolean}){
  const [page,setPage]=useUrlState<number>("ce_recipients_page",1);
  const recipients=useResource<{items:{id:number;customer_id:number;template_id:number;status:string;created_at:string;attempted_at:string|null;sent_at:string|null;clicked_at:string|null;error_code:string|null}[];has_more:boolean}>(`/circles/notifications/campaigns/${id}/recipients?page=${page}&is_test=${isTest}`,true,false,manual);
  const states:Record<string,string>={scheduled:"В очереди",queued:"В очереди",sending:"Отправляется",sent:"Принято Telegram",error:"Ошибка",cancelled:"Отменено",unknown:"Результат неизвестен"};
  return <AdminSectionPanel title={`Получатели кампании №${id}`} description="Принято Telegram — подтверждение отправки, а не прочтения. Переход учитывается по кнопке уведомления.">
    {recipients.error&&<ErrorNotice error={recipients.error} retry={recipients.reload}/>}
    {!recipients.data?!recipients.error&&<Loading/>:!recipients.data.items.length?<Empty>Получатели ещё не добавлены.</Empty>:<><DataTable label="Получатели уведомлений" head={["Пользователь","Шаблон","Состояние","Попытка","Отправлено","Переход","Ошибка"]}>{recipients.data.items.map(row=><tr key={row.id}><td>№{row.customer_id}</td><td>№{row.template_id}</td><td>{states[row.status]??row.status}</td><td>{row.attempted_at?when(row.attempted_at):"—"}</td><td>{row.sent_at?when(row.sent_at):"—"}</td><td>{row.clicked_at?when(row.clicked_at):"—"}</td><td>{row.error_code??"—"}</td></tr>)}</DataTable><Pager page={page} more={recipients.data.has_more} change={setPage}/></>}
  </AdminSectionPanel>;
}

export function CirclesTasks({isTest,writable,canAnalytics,canContent,changed,guard}:{isTest:boolean;writable:boolean;canAnalytics:boolean;canContent:boolean;changed:(v:boolean)=>void;guard:Guard}){
  const [view,setView]=useUrlState<string>("ce_tasks_view","list"),[selected,setSelected]=useUrlState<string>("ce_task","");
  const [page,setPage]=useUrlState<number>("ce_tasks_page",1),tasks=useResource<{items:Task[];has_more:boolean}>(canContent?`/circles/tasks?kind=channel&page=${page}&is_test=${isTest}`:null,true,false,manual);
  const detail=useResource<Task>(canContent&&selected&&selected!=="new"?`/circles/tasks/${selected}?is_test=${isTest}`:null,true,false,manual);
  const task=detail.data??tasks.data?.items.find(t=>String(t.id)===selected)??null;
  return <div className="ce-workspace"><AdminSegmented label="Раздел заданий" value={canContent?view:"analytics"} onChange={v=>guard(()=>setView(v))} items={[...(canContent?[{value:"list",label:"Управление"}]:[]),...(canAnalytics?[{value:"analytics",label:"Аналитика"}]:[])]}/>
    {(view==="analytics"||!canContent)&&canAnalytics?<EngagementReport kind="tasks" isTest={isTest}/>:<>
      {tasks.error&&<ErrorNotice error={tasks.error} retry={tasks.reload}/>}
      {selected?(selected!=="new"&&!task?<>{detail.busy?<Loading/>:<ErrorNotice error={detail.error||"Задание не найдено"} retry={detail.reload}/>}<Button variant="outline" onClick={()=>setSelected("")}>К заданиям</Button></>:<><TaskEditor key={selected} task={task} isTest={isTest} writable={writable} changed={changed} saved={()=>{setSelected("");tasks.reload();}} cancel={()=>guard(()=>setSelected(""))}/>{task&&canAnalytics&&<TaskClaims id={task.id} isTest={isTest}/>}</>):
        <AdminSectionPanel title="Задания за подписку" description="Один канал — одна награда пользователю. Новые задания сначала сохраняются с проверкой доступа бота." actions={writable&&<Button onClick={()=>setSelected("new")}>Добавить задание</Button>}>
          {!tasks.data?!tasks.error&&<Loading/>:!tasks.data.items.length?<Empty>Добавьте канал и выберите награду в просмотрах.</Empty>:<><DataTable label="Задания за подписку" head={["Канал","Награда","Состояние","Проверка",...(writable?["Действия"]:[])]}>{tasks.data.items.map(t=><tr key={t.id}><td><Button variant="outline" onClick={()=>setSelected(String(t.id))}>{t.title}</Button></td><td>{num(t.reward)} просмотров</td><td>{t.published?"Включено":"Выключено"}</td><td><AdminStatus tone={t.channel_check_status==="ready"?"success":"warning"}>{checkLabel(t.channel_check_status)}</AdminStatus><small>{when(t.channel_checked_at)}</small></td>{writable&&<td><Button variant="outline" aria-label={`Изменить награду · ${t.title}`} onClick={()=>setSelected(String(t.id))}>Изменить награду</Button></td>}</tr>)}</DataTable><Pager page={page} more={tasks.data.has_more} change={setPage}/></>}
        </AdminSectionPanel>}
    </>}
  </div>;
}

function TemplateEditor({template,writable,changed,saved}:{template:Template;writable:boolean;changed:(v:boolean)=>void;saved:()=>void}){
  const emojis=useResource<CircleEmoji[]>("/circles/emoji",true,false,manual),mutation=useMutation(true);
  return <form className="partners-form" onChange={()=>changed(true)} onSubmit={async e=>{e.preventDefault();const form=new FormData(e.currentTarget);if(!e.currentTarget.reportValidity())return;
    if(await mutation.run(`/circles/notifications/templates/${template.id}`,{message:String(form.get("message")),rich_text:richForm(form,"message"),enabled:form.has("enabled")},"PUT")){changed(false);saved();}}}>
    <fieldset disabled={!writable||mutation.busy}><CirclesRichField name="message" label="Текст уведомления" initial={template.message} formatting={template.rich_text?.message} catalog={emojis.data??undefined} limit={500} rows={4} dirty={changed}/>
      <label><input name="enabled" type="checkbox" defaultChecked={template.enabled}/> Использовать шаблон</label>{writable&&<Button type="submit">Сохранить шаблон</Button>}</fieldset>
    {mutation.error&&<ErrorNotice error={mutation.error}/>} {mutation.success&&<p role="status">Шаблон сохранён.</p>}
    {emojis.error&&<ErrorNotice error={emojis.error} retry={emojis.reload}/>}
  </form>;
}

export function CirclesCampaigns({isTest,writable,canAnalytics,canContent,changed,guard}:{isTest:boolean;writable:boolean;canAnalytics:boolean;canContent:boolean;changed:(v:boolean)=>void;guard:Guard}){
  const [view,setView]=useUrlState<string>("ce_notices_view","scenarios"),[chosen,setChosen]=useUrlState<string>("ce_template",""),[campaign,setCampaign]=useUrlState<string>("ce_campaign","");
  const policy=useResource<Policy>(canContent&&view==="scenarios"?"/circles/notifications/policy":null,true,false,manual);
  const templates=useResource<Template[]>(canContent&&view==="templates"?"/circles/notifications/templates":null,true,false,manual),mutation=useMutation(true);
  const [page,setPage]=useUrlState<number>("ce_campaigns_page",1),campaigns=useResource<{items:{id:number;kind:string;created_at:string;ready_at:string}[];has_more:boolean}>(canContent&&view==="campaigns"?`/circles/notifications/campaigns?is_test=${isTest}&page=${page}`:null,true,false,manual);
  const selected=templates.data?.find(t=>String(t.id)===chosen)??templates.data?.[0];
  return <div className="ce-workspace"><AdminSegmented label="Раздел уведомлений" value={canContent?view:"analytics"} onChange={v=>guard(()=>setView(v))} items={[...(canContent?[{value:"scenarios",label:"Сценарии"},{value:"templates",label:"Шаблоны"},{value:"campaigns",label:"Кампании"}]:[]),...(canAnalytics?[{value:"analytics",label:"Аналитика"}]:[])]}/>
    {(view==="analytics"||!canContent)&&canAnalytics?<EngagementReport kind="notifications" isTest={isTest}/>:view==="templates"?<AdminSectionPanel title="Тексты уведомлений" description="Премиум-эмодзи, форматирование и предпросмотр. Без новинок не обещаем новые публикации.">
      {templates.error&&<ErrorNotice error={templates.error} retry={templates.reload}/>}{!templates.data?!templates.error&&<Loading/>:<><div className="ce-template-list">{templates.data.map(t=><Button variant={selected?.id===t.id?"default":"outline"} key={t.id} onClick={()=>guard(()=>setChosen(String(t.id)))}>{campaignLabel(t.kind)} · {t.id}</Button>)}</div>{selected&&<TemplateEditor key={selected.id} template={selected} writable={writable} changed={changed} saved={templates.reload}/>}</>}
    </AdminSectionPanel>:view==="campaigns"?<AdminSectionPanel title="Кампании" description="Получатели обрабатываются постепенно. Старый каталог при включении не рассылается.">
      {campaigns.error&&<ErrorNotice error={campaigns.error} retry={campaigns.reload}/>}{!campaigns.data?!campaigns.error&&<Loading/>:!campaigns.data.items.length?<Empty>Кампаний пока нет.</Empty>:<><DataTable label="Кампании уведомлений" head={["Кампания","Создана","Не раньше"]}>{campaigns.data.items.map(c=><tr key={c.id}><td>{canAnalytics?<Button variant="outline" onClick={()=>setCampaign(String(c.id))}>{campaignLabel(c.kind)} · №{c.id}</Button>:`${campaignLabel(c.kind)} · №${c.id}`}</td><td>{when(c.created_at)}</td><td>{when(c.ready_at)}</td></tr>)}</DataTable><Pager page={page} more={campaigns.data.has_more} change={setPage}/></>}
    </AdminSectionPanel>:<AdminSectionPanel title="Уведомления «Кружочков»" description="Новые задания и кружки отправляются после публикации, общим темпом до одного сообщения в секунду. Напоминания — после 30 минут бездействия, не чаще раза в четыре часа и до четырёх за 24 часа.">
      {policy.error&&<ErrorNotice error={policy.error} retry={policy.reload}/>}{!policy.data?!policy.error&&<Loading/>:<form key={JSON.stringify(policy.data)} className="partners-form" onChange={()=>changed(true)} onSubmit={async e=>{e.preventDefault();const form=new FormData(e.currentTarget);if(await mutation.run("/circles/notifications/policy",Object.fromEntries(["enabled","new_tasks","new_clips","recurring"].map(k=>[k,form.has(k)])),"PUT")){changed(false);policy.reload();}}}>
        <fieldset disabled={!writable||mutation.busy}>{[["enabled","Включить рекламные уведомления"],["new_tasks","Сообщать о новых заданиях"],["new_clips","Сообщать о новых кружках"],["recurring","Приглашать вернуться, даже без новинок"]].map(([key,label])=><label key={key}><input name={key} type="checkbox" defaultChecked={policy.data?.[key as keyof Policy]}/>{label}</label>)}{writable&&<Button type="submit">Сохранить сценарии</Button>}</fieldset>
        {mutation.error&&<ErrorNotice error={mutation.error}/>}<p>Уведомления включены всем пользователям текущего бота. Заблокировавшим бота сообщения не отправляются. Платёжные и реферальные сообщения продолжают работать при выключенных сценариях.</p>
      </form>}
    </AdminSectionPanel>}
    {view==="campaigns"&&campaign&&canAnalytics&&<><Button variant="outline" onClick={()=>setCampaign("")}>Закрыть получателей</Button><CampaignRecipients id={Number(campaign)} isTest={isTest}/></>}
  </div>;
}
