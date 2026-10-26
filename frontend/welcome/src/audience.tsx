import React, { useEffect, useRef, useState } from "react";
import { api, requestId } from "./api";
import { ChainComposer, ChainPreview, validateChain } from "./editor/composer";
import { blankStep } from "./editor/types";
import { ExitDialog } from "./editor/exit-dialog";
import {DetailStrip, PageIntro, WorkspaceIcon} from "./miniapp-workspace";
import type { Chain } from "./editor/types";

type Bot = { id: number; username: string; display_name: string };
type Channel = { id: number; title: string; username: string };
type Contact = {
  id: number;
  bot_id: number;
  username: string;
  first_name: string;
  last_name: string;
  status: string;
  consented_at?: string;
  unsubscribed_at?: string;
  source_channel_id?: number;
};
type Broadcast = {
  id: number;
  bot_id: number;
  name: string;
  status: string;
  scheduled_at?: string;
  created_at: string;
  stats: Record<string, number>;
};

const statusLabel: Record<string, string> = {
  none: "Недоступен для рассылок",
  active: "Активен",
  unsubscribed: "Отписался",
  blocked: "Заблокировал",
};

export function AudiencePage({ bots, activeBot, onBotChange }: { bots: Bot[]; activeBot: number | null; onBotChange: (id: number) => void }) {
  const [items, setItems] = useState<Contact[]>([]);
  const [channels, setChannels] = useState<Channel[]>([]);
  const [sourceChannel, setSourceChannel] = useState("");
  const [total, setTotal] = useState<number | null>(null);
  const [channelBot, setChannelBot] = useState<number | null>(null);
  const effectiveChannel = channelBot === activeBot ? sourceChannel : "";
  const [reload, setReload] = useState(0);
  const [status, setStatus] = useState("active");
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [composing, setComposing] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (composing) return;
    const timer = window.setTimeout(() => setSearch(query), 300);
    return () => window.clearTimeout(timer);
  }, [query, composing]);
  const audienceKey = `${activeBot}:${effectiveChannel}:${status}:${search}`;
  const [loadedKey, setLoadedKey] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setTotal(null); setError("");
    const params = new URLSearchParams({ status_filter: status, q: search });
    if (activeBot) params.set("bot_id", String(activeBot));
    if (effectiveChannel) params.set("source_channel_id", effectiveChannel);
    api<{ items: Contact[]; total: number }>(`/audience?${params}`, {signal: controller.signal})
      .then((value) => { if (!controller.signal.aborted) { setItems(value.items); setTotal(value.total); setLoadedKey(audienceKey); setError(""); } })
      .catch((e) => { if (!controller.signal.aborted) setError((e as Error).message); });
    return () => controller.abort();
  }, [activeBot, effectiveChannel, status, search, reload, audienceKey]);
  useEffect(() => {
    const controller = new AbortController();
    setSourceChannel(""); setChannels([]);
    if (!activeBot) { setChannels([]); return; }
    api<{channels: Channel[]}>(`/bots/${activeBot}`, {signal:controller.signal}).then(value=>{if(!controller.signal.aborted)setChannels(value.channels)}).catch(()=>{});
    return ()=>controller.abort();
  }, [activeBot]);
  const exportParams = new URLSearchParams();
  if (activeBot) exportParams.set("bot_id", String(activeBot));
  if (effectiveChannel) exportParams.set("source_channel_id", effectiveChannel);
  return <section className="audience-page" aria-busy={!error && loadedKey !== audienceKey}>
    <PageIntro eyebrow="ЛИЧНЫЙ ДИАЛОГ С БОТОМ" title="База подписчиков" description="Люди, с которыми уже начался диалог. Отписавшиеся и заблокировавшие бота исключаются из рассылок." actions={<div className="workspace-contact-count"><WorkspaceIcon name="people"/><div><b aria-live="polite">{error ? "—" : total === null || loadedKey !== audienceKey ? "Загружаем…" : total}</b><small>по выбранным фильтрам</small></div></div>}/>
    <div className="workspace-filter-heading"><WorkspaceIcon name="people"/>Кого покажем в базе?</div><div className="audience-filters wet-panel">
      <label>Бот<select value={activeBot || ""} onChange={e=>onBotChange(Number(e.target.value))}>{bots.map(bot=><option key={bot.id} value={bot.id}>@{bot.username}</option>)}</select></label>
      <label>Источник<select value={effectiveChannel} onChange={e=>{setSourceChannel(e.target.value);setChannelBot(activeBot)}}><option value="">Все каналы</option>{channels.map(channel=><option key={channel.id} value={channel.id}>{channel.title}</option>)}</select></label>
      <label>Статус<select value={status} onChange={e=>setStatus(e.target.value)}><option value="active">Активные</option><option value="unsubscribed">Отписались</option><option value="blocked">Заблокировали</option><option value="all">Все</option></select></label>
      <div className="audience-search"><label htmlFor="audience-search">Поиск</label><div><input id="audience-search" type="search" ref={searchInput} value={query} onChange={e=>setQuery(e.target.value)} onCompositionStart={()=>setComposing(true)} onCompositionEnd={()=>setComposing(false)} onKeyDown={e=>{if(e.key==="Enter"&&!e.nativeEvent.isComposing)setSearch(query)}} placeholder="Имя или username"/>{query&&<button type="button" aria-label="Очистить поиск" onClick={()=>{setQuery("");setSearch("");searchInput.current?.focus()}}>×</button>}</div></div>
      <a className="button ghost" href={`/api/v1/audience.csv?${exportParams}`}>Скачать CSV</a>
    </div>
    {error&&<div className="composer-error" role="alert"><p>{error}</p><button type="button" className="button ghost" onClick={()=>setReload(value=>value+1)}>Повторить загрузку</button></div>}
    {!error && total !== null && loadedKey === audienceKey && (!items.length?<div className="empty-state wet-panel"><div><h3>{search||effectiveChannel||status!=="active"?"Ничего не найдено":"Подписчиков пока нет"}</h3><p>{search||effectiveChannel||status!=="active"?"Измените запрос или сбросьте фильтры, чтобы увидеть подписчиков.":"Пользователи появятся после запуска бота или личного сообщения. Одного приветствия по заявке в канал недостаточно."}</p>{(search||effectiveChannel||status!=="active")&&<button type="button" className="button ghost" onClick={()=>{setQuery("");setSearch("");setSourceChannel("");setStatus("active");searchInput.current?.focus()}}>Сбросить фильтры</button>}</div></div>:<div className="audience-list">{items.map(item=><article className="wet-panel workspace-contact-card" key={item.id}><span className="workspace-contact-avatar" aria-hidden="true">{(item.first_name||item.username||"?").slice(0,1).toUpperCase()}</span><div><strong>{[item.first_name,item.last_name].filter(Boolean).join(" ")||"Без имени"}</strong><small>@{item.username||"username не указан"}</small></div><span className={`consent-status ${item.status}`}>{statusLabel[item.status]||item.status}</span><small>{item.consented_at?new Date(item.consented_at).toLocaleString("ru-RU"):"Добавление после запуска бота"}</small></article>)}</div>)}
  </section>;
}

export function BroadcastsPage({ bots, activeBot, onBotChange }: { bots: Bot[]; activeBot: number | null; onBotChange: (id: number) => void }) {
  const [items, setItems] = useState<Broadcast[]>([]);
  const [creating, setCreating] = useState(false);
  const [confirmLaunch, setConfirmLaunch] = useState(false);
  const launchInFlight = useRef(false);
  const launchDraft = useRef<{ key: string; id?: number } | null>(null);
  const [name, setName] = useState("");
  const [schedule, setSchedule] = useState("");
  const [channels, setChannels] = useState<Channel[]>([]);
  const [sourceChannel, setSourceChannel] = useState("");
  const [audienceTotal, setAudienceTotal] = useState<number | null>(null);
  const [audienceError, setAudienceError] = useState("");
  const [audienceReload, setAudienceReload] = useState(0);
  const [loadedAudienceKey, setLoadedAudienceKey] = useState("");
  const [channelBot, setChannelBot] = useState<number | null>(null);
  const effectiveChannel = channelBot === activeBot ? sourceChannel : "";
  const audienceKey = `${activeBot}:${effectiveChannel}`;
  const audienceReady = loadedAudienceKey === audienceKey && audienceTotal !== null && !audienceError;
  const [chain, setChain] = useState<Chain>({ first_delay_seconds: 0, steps: [blankStep()] });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = () => api<{items: Broadcast[]}>("/broadcasts").then(v=>setItems(v.items)).catch(e=>setError((e as Error).message));
  useEffect(()=>{void load();}, []);
  useEffect(()=>{
    const controller = new AbortController();
    setSourceChannel(""); setChannels([]);
    if(!activeBot){setChannels([]);return;}
    api<{channels:Channel[]}>(`/bots/${activeBot}`, {signal:controller.signal}).then(value=>{if(!controller.signal.aborted)setChannels(value.channels)}).catch(()=>{});
    return ()=>controller.abort();
  },[activeBot]);
  useEffect(()=>{
    const controller = new AbortController();
    setAudienceTotal(null); setAudienceError("");
    if(!activeBot)return;
    const params=new URLSearchParams({bot_id:String(activeBot),status_filter:"active"});
    if(effectiveChannel)params.set("source_channel_id",effectiveChannel);
    api<{total:number}>(`/audience?${params}`, {signal:controller.signal})
      .then(value=>{if(!controller.signal.aborted){setAudienceTotal(value.total);setLoadedAudienceKey(audienceKey)}})
      .catch(e=>{if(!controller.signal.aborted)setAudienceError((e as Error).message)});
    return ()=>controller.abort();
  },[activeBot,effectiveChannel,audienceReload,audienceKey]);
  const saveAndLaunch = async (confirmed = false) => {
    if (launchInFlight.current) return;
    if (!activeBot) { setError("Сначала подключите бота."); return; }
    const problem = validateChain(chain);
    if (problem) { setError(problem); return; }
    if (!audienceReady) { setError("Дождитесь загрузки получателей."); return; }
    if (!audienceTotal) { setError("В выбранной аудитории пока нет пользователей, запустивших бота без отписки или блокировки."); return; }
    if (!confirmed) { setError(""); setConfirmLaunch(true); return; }
    launchInFlight.current = true;
    if (!launchDraft.current) launchDraft.current = { key: requestId() };
    setBusy(true); setError("");
    try {
      const step = chain.steps[0];
      const draft = launchDraft.current.id ? {id: launchDraft.current.id} : await api<{id:number}>("/broadcasts", {
        method:"POST",
        headers:{"Idempotency-Key":launchDraft.current.key},
        body:JSON.stringify({
          bot_id:activeBot,
          name:name.trim()||"Новая рассылка",
          source_channel_id:effectiveChannel?Number(effectiveChannel):null,
          content:{payload:step.payload,attachments:step.attachments,keyboard:step.keyboard},
        }),
      });
      launchDraft.current.id = draft.id;
      await api(`/broadcasts/${draft.id}/launch`, {method:"POST",body:JSON.stringify({scheduled_at:schedule?new Date(schedule).toISOString():null})});
      launchDraft.current = null; setConfirmLaunch(false);
      setCreating(false); setName(""); setSchedule(""); setSourceChannel(""); setChain({first_delay_seconds:0,steps:[blankStep()]});
      await load();
    } catch(e) { setError((e as Error).message); } finally { launchInFlight.current = false; setBusy(false); }
  };
  if (creating) return <section className="broadcast-editor"><button className="back-link" onClick={()=>setCreating(false)}>← К рассылкам</button><PageIntro eyebrow="НОВАЯ КАМПАНИЯ" title="Сообщение подписчикам" description="Выберите аудиторию, подготовьте сообщение и проверьте всё перед отправкой."/><div className="workspace-stage-label"><span>1</span>Получатели</div>{error&&!confirmLaunch&&<p className="composer-error" role="alert">{error}</p>}<div className="broadcast-target wet-panel"><label>Бот<select value={activeBot||""} onChange={e=>onBotChange(Number(e.target.value))}>{bots.map(bot=><option key={bot.id} value={bot.id}>@{bot.username}</option>)}</select></label><label>Источник<select value={effectiveChannel} onChange={e=>{setSourceChannel(e.target.value);setChannelBot(activeBot)}}><option value="">Все каналы</option>{channels.map(channel=><option key={channel.id} value={channel.id}>{channel.title}</option>)}</select></label><strong aria-live="polite">{audienceError ? "Не удалось загрузить получателей" : !audienceReady ? "Загружаем получателей…" : `${audienceTotal} получателей`}</strong>{audienceError && <div role="alert"><p>{audienceError}</p><button className="button ghost" type="button" onClick={()=>setAudienceReload(value=>value+1)}>Повторить загрузку</button></div>}</div><div className="workspace-stage-label"><span>2</span>Ваше сообщение</div><div className="workspace-composer-intro"><span><WorkspaceIcon name="send"/>Одно сообщение — для всех выбранных получателей</span><p>Сначала увидите подтверждение с количеством получателей. До этого момента ничего не отправляется.</p></div><label className="broadcast-name">Название<input value={name} maxLength={128} onChange={e=>setName(e.target.value)} placeholder="Например, анонс вебинара"/></label><div className="composer-layout"><ChainComposer value={chain} onChange={setChain} scope="owner" maxSteps={1} allowSubscribe={false}/><div className="desktop-preview"><h3>Предпросмотр</h3><ChainPreview chain={chain} scope="owner"/></div></div><div className="workspace-stage-label"><span>3</span>Время отправки</div><label className="broadcast-name">Отложить до<input type="datetime-local" value={schedule} onChange={e=>setSchedule(e.target.value)}/><small>Оставьте пустым, чтобы отправить сразу.</small></label><button className="button acid" disabled={busy||!audienceReady||!audienceTotal} onClick={()=>void saveAndLaunch()}>{busy?"Готовим аудиторию…":!audienceReady?"Получатели не загружены":schedule?`Запланировать для ${audienceTotal}`:`Запустить для ${audienceTotal}`}</button>{confirmLaunch&&<ExitDialog title={schedule ? "Запланировать рассылку?" : "Запустить рассылку?"} description={`Сообщение получат ${audienceTotal} подписчиков. После запуска содержимое и список получателей изменить нельзя.`} busy={busy} error={error} saveLabel={schedule ? "Запланировать рассылку" : "Запустить рассылку"} cancelLabel="Продолжить редактирование" onSave={()=>void saveAndLaunch(true)} onCancel={()=>{setConfirmLaunch(false);setError("");launchDraft.current=null}}/>}</section>;
  return <section><PageIntro eyebrow="НА СВЯЗИ С СООБЩЕСТВОМ" title="Рассылки" description="Анонсы, новости и полезные сообщения. Получатели фиксируются при запуске; /stop исключает пользователя из дальнейших отправок." actions={<button className="button acid" onClick={()=>setCreating(true)}>Создать<WorkspaceIcon name="send"/></button>}/>{error&&<p className="composer-error" role="alert">{error}</p>}{!items.length?<div className="empty-state wet-panel"><div><h3>Рассылок ещё нет</h3><p>Соберите первое сообщение и отправьте его подписчикам выбранного бота.</p></div></div>:<div className="broadcast-list">{items.map(item=><article className="wet-panel workspace-broadcast-card" key={item.id}><div className="workspace-broadcast-title"><span className="workspace-flow-icon"><WorkspaceIcon name="send"/></span><div><span className="workspace-broadcast-status">{({draft:"Черновик",scheduled:"Запланирована",running:"Отправляется",completed:"Завершена",canceled:"Отменена"} as Record<string,string>)[item.status]||item.status}</span><strong>{item.name}</strong><small>{new Date(item.scheduled_at||item.created_at).toLocaleString("ru-RU")}</small></div></div><DetailStrip items={[{label:"Ожидает",value:(item.stats.scheduled||0)+(item.stats.processing||0)+(item.stats.retry||0)},{label:"Отправлено",value:item.stats.sent||0},{label:"Ошибки",value:item.stats.failed||0},{label:"Заблокировали",value:item.stats.blocked||0},{label:"Отписались",value:item.stats.unsubscribed||0}]}/>{["scheduled","running"].includes(item.status)&&<button className="button ghost" onClick={()=>api(`/broadcasts/${item.id}/cancel`,{method:"POST"}).then(load).catch(e=>setError(e.message))}>Отменить</button>}</article>)}</div>}</section>;
}

export function LearningPage() {
  type LearningVideo = {id:number;slug:string;title:string;description:string;video_url:string;poster_url:string;duration_seconds:number;chapter_key:string;position_seconds:number;completed_at:string|null};
  type LearningData = {chapters:Array<{key:string;title:string}>;videos:LearningVideo[];progress:{completed:number;total:number;next_video_id:number|null}};
  const [data,setData]=useState<LearningData|null>(null);
  const [activeId,setActiveId]=useState<number|null>(null);
  const [error,setError]=useState("");
  const lastSent=useRef<Record<number,number>>({});
  useEffect(()=>{
    api<LearningData>("/learning").then(value=>{
      setData(value);
      const requested=new URLSearchParams(window.location.search).get("lesson");
      const selected=value.videos.find(video=>video.slug===requested)?.id||value.progress.next_video_id||value.videos[0]?.id||null;
      setActiveId(selected);
    }).catch(e=>setError((e as Error).message));
  },[]);
  const saveProgress=async(video:LearningVideo,position:number,event:"progress"|"ended"="progress",force=false)=>{
    const seconds=Math.max(0,Math.floor(position));
    if(!force&&event==="progress"&&lastSent.current[video.id]!==undefined&&Math.abs(seconds-lastSent.current[video.id])<10)return;
    lastSent.current[video.id]=seconds;
    try{
      const saved=await api<{position_seconds:number;completed_at:string|null}>(`/learning/${video.id}/progress`,{method:"PATCH",body:JSON.stringify({position_seconds:seconds,event})});
      setData(current=>{
        if(!current)return current;
        const videos=current.videos.map(item=>item.id===video.id?{...item,...saved}:item);
        const completed=videos.filter(item=>item.completed_at).length;
        const next=videos.find(item=>!item.completed_at)?.id||videos[0]?.id||null;
        return {...current,videos,progress:{...current.progress,completed,next_video_id:next}};
      });
    }catch(e){setError((e as Error).message)}
  };
  const active=data?.videos.find(video=>video.id===activeId)||data?.videos[0];
  const activeIndex=active&&data?data.videos.findIndex(video=>video.id===active.id):-1;
  const nextVideo=data&&activeIndex>=0?data.videos[activeIndex+1]:undefined;
  const percent=data?.progress.total?Math.round(data.progress.completed/data.progress.total*100):0;
  if(!data&&!error)return <section><div className="learning-skeleton wet-panel">Готовим маршрут обучения…</div></section>;
  return <section className="learning-page">
    <PageIntro eyebrow="ВАШ СЛЕДУЮЩИЙ НАВЫК" title="Видеообучение" description="Короткие уроки, после которых всё получается. Продолжайте с того места, где остановились." actions={<span className="workspace-learning-count"><WorkspaceIcon name="play"/>{data?.progress.completed||0} из {data?.progress.total||0}</span>}/>{data&&<DetailStrip items={[{label:"Ваш прогресс",value:`${percent}% пройдено`},{label:"Уроков в маршруте",value:data.videos.length},{label:"Можно продолжить",value:active?.title||"Выберите урок"}]}/>}
    {error&&<p className="composer-error" role="alert">{error}</p>}
    {active&&data?<div className="learning-workspace">
      <article className="learning-player wet-panel">
        <div className="learning-player-copy"><span>УРОК {activeIndex+1} ИЗ {data.videos.length}</span><h3>{active.title}</h3><p>{active.description}</p><em>{active.duration_seconds} сек.</em></div>
        <video key={active.id} controls playsInline preload="metadata" poster={active.poster_url||undefined} aria-label={active.title}
          onLoadedMetadata={event=>{const video=event.currentTarget;if(active.position_seconds>0&&active.position_seconds<video.duration-2)video.currentTime=active.position_seconds}}
          onTimeUpdate={event=>void saveProgress(active,event.currentTarget.currentTime)}
          onPause={event=>void saveProgress(active,event.currentTarget.currentTime,"progress",true)}
          onEnded={event=>void saveProgress(active,event.currentTarget.duration,"ended",true)}>
          <source src={active.video_url} type="video/mp4"/>Ваш Telegram не поддерживает встроенное видео. <a href={active.video_url} target="_blank" rel="noreferrer">Открыть урок</a>.
        </video>
        <footer><span>{active.completed_at?"✓ Урок просмотрен":active.position_seconds?`Продолжить с ${active.position_seconds} сек.`:"Можно начинать"}</span>{nextVideo&&<button className="button acid" onClick={()=>setActiveId(nextVideo.id)}>Следующий урок →</button>}</footer>
      </article>
      <aside className="learning-route wet-panel">
        <header><div><span>ВАШ ПРОГРЕСС</span><b>{percent}%</b></div><progress max="100" value={percent}>{percent}%</progress></header>
        {data.chapters.map(chapter=><section key={chapter.key}><h3>{chapter.title}</h3>{data.videos.filter(video=>video.chapter_key===chapter.key).map(video=><button className={video.id===active.id?"active":""} key={video.id} onClick={()=>setActiveId(video.id)}><i>{video.completed_at?"✓":String(data.videos.indexOf(video)+1).padStart(2,"0")}</i><span><b>{video.title}</b><small>{video.duration_seconds} сек.</small></span></button>)}</section>)}
      </aside>
    </div>:<div className="empty-state wet-panel"><div><h3>Видео временно недоступны</h3><p>Повторите открытие экрана позже.</p></div></div>}
  </section>;
}
