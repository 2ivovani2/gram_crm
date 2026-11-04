import React,{useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {updateUrl} from "../url-state";
import {statusText} from "./api";
// Filter composition follows 21st table-12; native controls and server pagination remain canonical.
export function RecordFilters({path,selection,dates=true}:{path:string;selection:{q:string;status:string;from:string;to:string};dates?:boolean}){
  const [draft,setDraft]=useState(selection);
  const states:Record<string,string[]>={catalog:["draft","published","archived"],bots:["active","connecting","paused","error","detaching","detached"],sales:["confirmed","pending","failed","refunded"],payouts:["requested","approved","processing","paid","rejected","unknown","failed"]};
  const invalid=Boolean(dates&&draft.from&&draft.to&&draft.from>draft.to);
  const apply=(value:typeof draft)=>updateUrl({[`partners_${path}_q`]:value.q,[`partners_${path}_status`]:value.status,[`partners_${path}_from`]:value.from,[`partners_${path}_to`]:value.to,[`partners_${path}_page`]:1});
  return <form noValidate className="partners-record-filters" onSubmit={event=>{event.preventDefault();if(!invalid)apply(draft)}}><label>Поиск<input value={draft.q} onChange={e=>setDraft({...draft,q:e.target.value})} placeholder={path==="owners"?"Имя, username или Telegram ID":"Бот, username или ID"}/></label>{states[path]&&<label>Статус<select value={draft.status} onChange={e=>setDraft({...draft,status:e.target.value})}><option value="all">Все статусы</option>{states[path].map(status=><option key={status} value={status}>{statusText[status]||status}</option>)}</select></label>}{dates&&<><label>С даты<input type="date" value={draft.from} max={draft.to||undefined} onChange={e=>setDraft({...draft,from:e.target.value})}/></label><label>По дату<input type="date" value={draft.to} min={draft.from||undefined} onChange={e=>setDraft({...draft,to:e.target.value})}/></label></>}<div className="partners-filter-actions"><Button type="submit" disabled={invalid}>Применить</Button><Button type="button" variant="ghost" onClick={()=>apply({q:"",status:"all",from:"",to:""})}>Сбросить</Button></div>{invalid&&<p role="alert">Дата окончания должна быть не раньше даты начала.</p>}<small>{dates?"Даты включительно · Москва. ":""}Поиск по всем страницам.</small></form>;
}

