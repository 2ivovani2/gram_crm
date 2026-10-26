import React, {useEffect, useRef} from "react";
import {Button} from "@santi020k/lumen-react";

export type WorkspaceIconName = "message"|"people"|"send"|"bot"|"spark"|"play"|"wallet"|"chart"|"arrow"|"check"|"shield";
export function WorkspaceIcon({name}:{name:WorkspaceIconName}) {
  const paths:Record<WorkspaceIconName,React.ReactNode>={
    message:<><path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H5l-3 3V7a5 5 0 0 1 5-5h8a5 5 0 0 1 5 5z"/><path d="M7 8h8M7 12h5"/></>,
    people:<><circle cx="9" cy="8" r="3"/><path d="M3 20v-2a6 6 0 0 1 12 0v2M16 5a3 3 0 0 1 0 6M18 14a5 5 0 0 1 3 4v2"/></>,
    send:<><path d="m22 2-7 20-4-9L2 9zM11 13 22 2"/></>,
    bot:<><rect x="4" y="7" width="16" height="13" rx="5"/><path d="M12 3v4M8 12v2M16 12v2M9 17h6"/></>,
    spark:<><path d="m12 2 2.5 7.5L22 12l-7.5 2.5L12 22l-2.5-7.5L2 12l7.5-2.5z"/></>,
    play:<><circle cx="12" cy="12" r="9"/><path d="m10 8 6 4-6 4z"/></>,
    wallet:<><rect x="3" y="5" width="18" height="15" rx="4"/><path d="M3 8h18M16 13h5M16 3 6 5"/></>,
    chart:<><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></>,
    arrow:<><path d="M4 12h16M14 6l6 6-6 6"/></>,
    check:<path d="m5 12 4 4L19 6"/>,
    shield:<><path d="m12 2 8 3v6c0 5-8 11-8 11S4 16 4 11V5z"/><path d="m8 11 3 3 5-5"/></>,
  };
  return <svg viewBox="0 0 24 24" className="workspace-icon" aria-hidden="true">{paths[name]}</svg>;
}

// Adapted from Magic UI Number Ticker: locale-aware DOM updates, with no animation dependency.
export function AnimatedNumber({value}:{value:number}) {
  const element=useRef<HTMLSpanElement>(null), previous=useRef(0);
  const formatted=value.toLocaleString("ru-RU");
  useEffect(()=>{
    const node=element.current;
    if(!node)return;
    if(matchMedia("(prefers-reduced-motion: reduce)").matches){node.textContent=formatted;previous.current=value;return;}
    const from=previous.current, started=performance.now(); let frame=0;
    const tick=(now:number)=>{const progress=Math.min((now-started)/600,1);node.textContent=Math.round(from+(value-from)*(1-Math.pow(1-progress,3))).toLocaleString("ru-RU");if(progress<1)frame=requestAnimationFrame(tick)};
    const motion=matchMedia("(prefers-reduced-motion: reduce)");
    const finish=()=>{if(motion.matches){cancelAnimationFrame(frame);node.textContent=formatted;}};
    motion.addEventListener("change",finish);
    frame=requestAnimationFrame(tick);previous.current=value;
    return()=>{cancelAnimationFrame(frame);motion.removeEventListener("change",finish)};
  },[value,formatted]);
  return <span className="workspace-number"><span className="workspace-sr-only">{formatted}</span><span ref={element} aria-hidden="true">{formatted}</span></span>;
}

// Blur Fade / Animated List from Magic UI, adapted to CSS and immediate accessible content.
export function MotionGroup({children,className=""}:{children:React.ReactNode;className?:string}) {
  return <div className={`workspace-motion-group ${className}`}>{React.Children.map(children,(child,index)=><div className="workspace-motion-item" style={{"--reveal-delay":`${Math.min(index,5)*55}ms`} as React.CSSProperties}>{child}</div>)}</div>;
}
export function PageIntro({eyebrow,title,description,actions,children}:{eyebrow:string;title:string;description?:string;actions?:React.ReactNode;children?:React.ReactNode}) {
  return <header className="workspace-page-intro"><div><span className="eyebrow">{eyebrow}</span><h2>{title}</h2>{description&&<p>{description}</p>}</div>{actions&&<div className="workspace-intro-actions">{actions}</div>}{children}</header>;
}
export function ActionTile({icon,title,description,onClick,meta,tone="lime"}:{icon:WorkspaceIconName;title:string;description:string;onClick:()=>void;meta?:React.ReactNode;tone?:"lime"|"cyan"|"neutral"}) {
  return <button className={`workspace-action-tile ${tone}`} onClick={onClick}><span className="workspace-tile-icon"><WorkspaceIcon name={icon}/></span><span className="workspace-tile-copy"><strong>{title}</strong><small>{description}</small>{meta&&<span className="workspace-tile-meta">{meta}</span>}</span><WorkspaceIcon name="arrow"/></button>;
}
export function MetricCard({icon,label,value,detail,tone="neutral"}:{icon:WorkspaceIconName;label:string;value:number|string;detail:string;tone?:"lime"|"cyan"|"neutral"}) {
  return <article className={`workspace-metric-card ${tone}`} aria-label={label}><div><span>{label}</span><WorkspaceIcon name={icon}/></div><strong>{typeof value==="number"?<AnimatedNumber value={value}/>:value}</strong><small>{detail}</small></article>;
}
export function DetailStrip({items}:{items:Array<{label:string;value:React.ReactNode}>}) {
  return <dl className="workspace-detail-strip">{items.map(item=><div key={item.label}><dt>{item.label}</dt><dd>{item.value}</dd></div>)}</dl>;
}
export function SetupJourney({steps}:{steps:Array<{label:string;done:boolean}>}) {
  const complete=steps.filter(step=>step.done).length,current=steps.findIndex(step=>!step.done);
  return <section className="workspace-journey"><header><span><WorkspaceIcon name="shield"/>Подготовка приветствия</span><b>{complete} из {steps.length}</b></header><ol>{steps.map((step,index)=><li key={step.label} className={step.done?"done":""} aria-current={current===index?"step":undefined}><span>{step.done?<WorkspaceIcon name="check"/>:index+1}</span><div><strong>{step.label}</strong><small>{step.done?"Готово":current===index?"Следующий шаг":"Впереди"}</small></div></li>)}</ol></section>;
}
export function MessageSnapshot({name,published}:{name?:string;published:boolean}) {
  return <aside className="workspace-snapshot" aria-label="Сценарий приветствия"><header><span className="workspace-snapshot-avatar"><WorkspaceIcon name="bot"/></span><div><b>Ваше первое впечатление</b><small>Сценарий в Telegram</small></div><span className="workspace-snapshot-dots" aria-hidden="true">•••</span></header><div className="workspace-snapshot-thread"><div className="workspace-event"><WorkspaceIcon name="people"/><span>Участник отправляет заявку</span></div><span className="workspace-thread-line" aria-hidden="true"/><div className="workspace-message-bubble"><span><WorkspaceIcon name="spark"/>Ваше приветствие</span><strong>{name||"Здесь начинается знакомство"}</strong><p>{name?"Сообщения, медиа и кнопки вашей цепочки.":"Расскажите о канале и помогите участнику сделать первый шаг."}</p><footer>{published?"Версия опубликована":"Настройте и опубликуйте цепочку"}<WorkspaceIcon name={published?"check":"message"}/></footer></div></div><div className="workspace-snapshot-caption">{name?"Схема сценария. Содержимое — в редакторе.":"Пример сценария. Не отправляется участникам."}</div></aside>;
}
export function HomeOverview({bots,channels,flows,published,flowName,stats,busy,error,onNext,onAudience,onBroadcasts,onLearning,onRetry}:{bots:number;channels:number;flows:number;published:boolean;flowName?:string;stats:Record<string,number>|null;busy:boolean;error:string;onNext:()=>void;onAudience:()=>void;onBroadcasts:()=>void;onLearning:()=>void;onRetry:()=>void}) {
  const steps=[{label:"Бот",done:bots>0},{label:"Канал",done:channels>0},{label:"Приветствие",done:flows>0},{label:"Запуск",done:published}];
  const title=!bots?"Подключите первого бота.":!channels?"Добавьте канал.":!flows?"Создайте приветствие.":published?"Приветствие под контролем.":"Пора запустить приветствие.";
  return <div className="workspace-home"><PageIntro eyebrow="ВАШЕ РАБОЧЕЕ ПРОСТРАНСТВО" title="Сегодня в Gramly" description="От первого знакомства — к живому сообществу."/><div className="workspace-home-top"><section className="workspace-next-step"><span className="workspace-chip"><span/>{published?"Цепочка опубликована":"Следующий шаг"}</span><h1>{title}</h1><p>{!bots?"Подключите бота, а мы поможем встретить каждого нового участника.":!channels?"Добавьте канал и дайте боту право приглашать участников.":published?"Все инструменты рядом: приветствия, подписчики и ваши следующие сообщения.":"Добавьте свой голос, проверьте сообщение и выберите каналы для запуска."}</p><Button className="button acid quick-action" onClick={onNext}>{!bots?"Подключить бота":!channels?"Открыть бота":"Настроить приветствие"}<WorkspaceIcon name="arrow"/></Button><div className="workspace-next-note"><WorkspaceIcon name="shield"/>Настройки и черновики синхронизируются с ботом</div></section><MessageSnapshot name={flowName} published={published}/></div><SetupJourney steps={steps}/><div className="dashboard-heading"><h2>Кабинет в цифрах</h2><span>{busy?"Обновляем…":"Ваши боты и каналы"}</span></div><MotionGroup className="workspace-metric-grid"><MetricCard icon="send" label="Доставлено" value={stats?.delivered??"—"} detail="Приветствия участникам" tone="lime"/><MetricCard icon="people" label="Подписчики" value={stats?.contacts??"—"} detail="В базе ваших ботов" tone="cyan"/><MetricCard icon="bot" label="Боты" value={stats?.bots??"—"} detail="Ваши подключения"/><MetricCard icon="message" label="Каналы" value={stats?.channels??"—"} detail="Подключено к ботам"/></MotionGroup>{busy&&<p role="status">Статистика загружается…</p>}{error&&<div className="workspace-inline-error" role="alert"><p>{stats?"Не удалось обновить статистику. Показаны последние значения.":"Статистика временно недоступна."} {error}</p><button className="button ghost" disabled={busy} onClick={onRetry}>Повторить статистику</button></div>}<PageIntro eyebrow="ПОД РУКОЙ" title="Что сделаем дальше?"/><MotionGroup className="workspace-action-grid"><ActionTile icon="people" title="Познакомиться с аудиторией" description="Кто уже запустил вашего бота" onClick={onAudience} tone="cyan"/><ActionTile icon="send" title="Подготовить рассылку" description="Написать тем, кто ждёт ваших новостей" onClick={onBroadcasts}/><ActionTile icon="play" title="Освоить возможности" description="Короткие уроки о главном" onClick={onLearning} tone="neutral"/></MotionGroup></div>;
}

export function EditorStageRail({page,busy,onEdit,onReview}:{page:"edit"|"review";busy:boolean;onEdit:()=>void;onReview:()=>void}) {
  return <nav className="editor-stages workspace-stage-rail" aria-label="Настройка цепочки"><button aria-label="1. Сообщения" aria-current={page==="edit"?"step":undefined} disabled={busy} onClick={onEdit}><span className="workspace-stage-index">1</span><span><strong>Сообщения</strong><small>Текст, медиа и кнопки</small></span></button><button aria-label="2. Проверка и запуск" aria-current={page==="review"?"step":undefined} disabled={busy} onClick={onReview}><span className="workspace-stage-index">2</span><span><strong>Проверка и запуск</strong><small>Каналы и публикация</small></span></button></nav>;
}
