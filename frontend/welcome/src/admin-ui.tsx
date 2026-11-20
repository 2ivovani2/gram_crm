import React, {useRef, useState} from "react";
import "./admin-workspace.css";

export type AdminNavigationItem = {name:string;label:string;hint:string;group?:string;icon:React.ReactNode};

/** Adapted from 21st.dev/@arunachalam/components/sidebar-with-chrome-like-tabs; domain navigation stays in AdminApp. */
export function AdminShell({items,active,onNavigate,busy,children}:{items:AdminNavigationItem[];active:string;onNavigate(name:string):void;busy:boolean;children:React.ReactNode}) {
  const [compact,setCompact]=useState(false);
  const current=items.find(item=>item.name===active);
  return <div className={`admin-shell control-v2 admin-refresh admin-studio studio-v3 ${compact?"is-compact":""}`}>
    <a className="admin-skip" href="#admin-workspace">К содержимому</a>
    <div className={`admin-network-progress ${busy?"visible":""}`} aria-hidden="true"/>
    <aside className="studio-rail">
      <div className="studio-brand"><span className="studio-brand-mark" aria-hidden="true">G<span/></span><div><strong>Gramly</strong><small>Центр управления</small></div><button className="studio-collapse" onClick={()=>setCompact(value=>!value)} aria-label={compact?"Развернуть навигацию":"Свернуть навигацию"} aria-expanded={!compact}><svg viewBox="0 0 24 24" aria-hidden="true"><path d={compact?"m10 7 5 5-5 5":"m14 7-5 5 5 5"}/></svg></button></div>
      <div className="studio-space"><span className="studio-space-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/><rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/></svg></span><div><strong>Рабочее пространство</strong><small>Сервисы Gramly</small></div></div>
      <nav aria-label="Разделы администрирования">{items.map(item=><React.Fragment key={item.name}>{item.group&&<span className="admin-nav-group">{item.group}</span>}<button className={active===item.name?"active":""} onClick={()=>onNavigate(item.name)} aria-current={active===item.name?"page":undefined} title={compact?item.label:undefined}>{item.icon}<b>{item.label}</b><small>{item.hint}</small><span className="studio-nav-indicator" aria-hidden="true"/></button></React.Fragment>)}</nav>
      <footer className="studio-identity"><span aria-hidden="true">G</span><div><strong>Команда Gramly</strong><small>Защищённый вход · SSO</small></div><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 7 3v6c0 4-4 7-7 9-3-2-7-5-7-9V6l7-3Z"/><path d="m8 12 3 3 5-6"/></svg></footer>
    </aside>
    <main id="admin-workspace"><div className="studio-topbar"><div><span>Рабочее пространство</span><i aria-hidden="true">/</i><strong>{current?.label}</strong></div><a className="studio-help-link" href="https://t.me/gramlymanager" target="_blank" rel="noreferrer">Поддержка ↗</a></div><div className="studio-route" key={active}>{children}</div></main>
  </div>;
}

export function AdminPageHeader({eyebrow,title,description,children}:{eyebrow?:string;title:string;description?:string;children?:React.ReactNode}) {
  return <header className="studio-page-header"><div>{eyebrow&&<span className="studio-eyebrow"><i aria-hidden="true"/>{eyebrow}</span>}<h1>{title}</h1>{description&&<p>{description}</p>}</div>{children&&<div className="studio-header-actions">{children}</div>}</header>;
}

export function AdminMetricCard({label,value,detail,tone="neutral",icon,className=""}:{label:string;value:React.ReactNode;detail?:React.ReactNode;tone?:"neutral"|"brand"|"info"|"success";icon?:React.ReactNode;className?:string}) {
  return <article className={`studio-metric tone-${tone} ${className}`}><div className="studio-metric-label"><span>{label}</span>{icon&&<span className="studio-metric-icon" aria-hidden="true">{icon}</span>}</div><strong key={String(value)}>{value}</strong>{detail&&<small>{detail}</small>}</article>;
}

export function AdminSectionPanel({title,meta,description,actions,children,className=""}:{title?:string;meta?:React.ReactNode;description?:string;actions?:React.ReactNode;children:React.ReactNode;className?:string}) {
  return <section className={`studio-panel ${className}`}>{(title||meta||actions)&&<header><div>{title&&<h2>{title}</h2>}{description&&<p>{description}</p>}</div><div className="studio-panel-meta">{meta&&<small>{meta}</small>}{actions}</div></header>}<div className="studio-panel-body">{children}</div></section>;
}

export function AdminDataToolbar({children,className="",label="Фильтры"}:{children:React.ReactNode;className?:string;label?:string}) {
  return <div className={`studio-data-toolbar ${className}`} role="group" aria-label={label}>{children}</div>;
}

export function AdminStatus({children,tone="neutral"}:{children:React.ReactNode;tone?:"neutral"|"success"|"warning"|"danger"|"info"}) {
  return <span className={`studio-status tone-${tone}`}><i aria-hidden="true"/>{children}</span>;
}

/** Active-pill composition adapted from 21st.dev/@ruixen.ui/components/badge-tabs. */
export function AdminSegmented({items,value,onChange,label,className="",selection="buttons"}:{items:{value:string;label:string;badge?:number}[];value:string;onChange(value:string):void;label:string;className?:string;selection?:"buttons"|"radio"}) {
  const active=Math.max(0,items.findIndex(item=>item.value===value));
  const refs=useRef<(HTMLButtonElement|null)[]>([]), radio=selection==="radio";
  // RangeControl keyboard pattern inspected in 21st @isaiahbjork/app-dashboard-shell.
  const keys=(event:React.KeyboardEvent)=>{
    if(!radio||!items.length)return;
    const next=event.key==="Home"?0:event.key==="End"?items.length-1:
      ["ArrowRight","ArrowDown"].includes(event.key)?(active+1)%items.length:
      ["ArrowLeft","ArrowUp"].includes(event.key)?(active-1+items.length)%items.length:null;
    if(next===null)return;
    event.preventDefault();onChange(items[next].value);refs.current[next]?.focus();
  };
  return <div className={`studio-segmented ${className}`} role={radio?"radiogroup":"group"} aria-label={label} onKeyDown={keys} style={{"--segment-count":items.length,"--segment-active":active} as React.CSSProperties}><span className="studio-segment-pill" aria-hidden="true"/>{items.map((item,index)=><button ref={node=>{refs.current[index]=node;}} type="button" key={item.value} className={item.value===value?"active":""} role={radio?"radio":undefined} aria-checked={radio?item.value===value:undefined} aria-pressed={radio?undefined:item.value===value} tabIndex={radio?(active===index?0:-1):undefined} onClick={()=>onChange(item.value)}>{item.label}{item.badge!==undefined&&<span className="studio-segment-badge" key={item.badge}>{item.badge}</span>}</button>)}</div>;
}
