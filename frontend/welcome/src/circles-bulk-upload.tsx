import React, {useEffect, useRef, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {mutationKey, partnersApi, PartnersError} from "./partners/api";
import {Confirm, ErrorNotice, Loading, useResource} from "./partners/shared";
import {CircleEmoji, CirclesRichField} from "./circles-rich-field";
import {addBulkRows, applyBulkValues, BULK_FIELD_LABELS, BULK_PAGE_SIZE, BulkAuthor, BulkDraft, BulkErrors,
  BulkField, BulkRow, BulkState, bulkTargets, checkedBulkDraft, clipPayload, editableBulkRow, emptyBulkDraft,
  resumeBulkDraft, validateBulkCommon, validateBulkRow} from "./circles-bulk-model";
import {closeBulkDraft, loadBulkDraft, pruneBulkFiles, saveBulkDraft} from "./circles-bulk-storage";
import "./circles-bulk.css";
import {CircleCrop,CircleVideoCrop,circleUploadPath} from "./circles-video-crop";

type Props={account?:string;initialAuthor?:BulkAuthor;canPrice:boolean;dirty:(value:boolean)=>void;
  retained:(value:boolean)=>void;done:()=>void};
type AuthorPage={items:BulkAuthor[];has_more:boolean};
const states:Record<BulkState,string>={draft:"Черновик",published:"Опубликован",archived:"Архив"};
const statusText:Record<BulkRow["status"],string>={queued:"Ожидает загрузки",uploading:"Загружаем и обрабатываем…",
  saving:"Сохраняем кружок…",success:"Кружок сохранён",error:"Ошибка",interrupted:"Не завершено",excluded:"Исключён после отказа"};
const fields=Object.keys(BULK_FIELD_LABELS) as BulkField[];
function message(error:unknown){return error instanceof Error?error.message:"Не удалось выполнить действие. Повторите попытку.";}
function BulkTitle({row, index, catalog, disabled, change}:{row:BulkRow;index:number;catalog?:CircleEmoji[];disabled:boolean;change:(next:BulkRow)=>void}){
  const [toolbar,setToolbar]=useState<HTMLDivElement|null>(null);
  const error=row.errors?.title||row.errors?.formatting;
  return <><td data-label="Название кружка"><CirclesRichField name={`bulk-title-${index}`} label={`Название кружка ${index+1}`}
    initial="" content={row.title} onValueChange={title=>change({...row,title,formattingError:undefined,errors:{...row.errors,title:undefined,formatting:undefined}})}
    toolbarTarget={toolbar} limit={128} disabled={disabled} invalid={!!error} errorId={error?`${row.uploadKey}-title-error`:undefined}
    dirty={()=>{}} catalog={catalog}/>{error&&<p className="circles-bulk-error" id={`${row.uploadKey}-title-error`}>{error}</p>}</td>
    <td data-label="Оформление названия"><div ref={setToolbar}/></td></>;
}
export default function CirclesBulkUpload({account,initialAuthor,canPrice,dirty,retained,done}:Props){
  const [draft,setDraft]=useState<BulkDraft>(()=>emptyBulkDraft(initialAuthor));
  const storageBlocked=useRef(false);
  const current=useRef(draft),alive=useRef(false),operation=useRef<Promise<unknown>>(Promise.resolve());
  const abort=useRef<AbortController|null>(null),fileInput=useRef<HTMLInputElement>(null),panel=useRef<HTMLElement>(null);
  const persisting=useRef(false),stop=useRef(false),activeKey=useRef<string|null>(null),removing=useRef(new Set<string>());
  const cancellation=useRef<Promise<unknown>>(Promise.resolve());
  const [removingBusy,setRemovingBusy]=useState(false),[removeTarget,setRemoveTarget]=useState<string|null>(null);
  const [interrupt,setInterrupt]=useState(false),[frameDraft,setFrameDraft]=useState<CircleCrop>();
  const [ready,setReady]=useState(false),[opened,setOpened]=useState(!!initialAuthor),[busy,setBusy]=useState(false);
  const [storageError,setStorageError]=useState(""),[error,setError]=useState(""),[version,reload]=useState(0);
  const [page,setPage]=useState(1),[query,setQuery]=useState(""),[search,setSearch]=useState(""),[authorPage,setAuthorPage]=useState(1);
  const [fileError,setFileError]=useState("");
  const [framing,setFraming]=useState<string|null>(null);
  const framingPanel=useRef<HTMLElement>(null);
  const [errorTarget,setErrorTarget]=useState<string|null>(null);
  useEffect(()=>{if(framing){framingPanel.current?.focus();framingPanel.current?.scrollIntoView({block:"start"});}},[framing]);
  const [commonErrors,setCommonErrors]=useState<BulkErrors>({});
  const [exclude,setExclude]=useState<string|null>(null);
  const [confirmation,setConfirmation]=useState<"apply"|"upload"|"close"|null>(null);
  const authors=useResource<AuthorPage>(opened?`/circles/authors?q=${encodeURIComponent(query)}&page=${authorPage}`:null,true,false,{refresh:"manual"});
  const emojis=useResource<CircleEmoji[]>(opened?"/circles/emoji":null,true,false,{refresh:"manual"});
  const callbacks=useRef({dirty,retained,done});callbacks.current={dirty,retained,done};
  function display(next:BulkDraft){current.current=next;if(alive.current)setDraft(next);}
  async function checkpoint(next:BulkDraft){
    display(next);
    try{await saveBulkDraft(account!,next);if(alive.current)setStorageError("");}
    catch(cause){storageBlocked.current=true;if(alive.current)setStorageError(message(cause));throw cause;}
  }
  function change(next:BulkDraft){void checkpoint(next).catch(()=>{});}
  function changeRow(key:string,update:(row:BulkRow)=>BulkRow){change({...current.current,rows:current.current.rows.map(row=>row.uploadKey===key?update(row):row)});}
  useEffect(()=>{
    alive.current=true;let release:()=>void=()=>{};const controller=new AbortController();
    setReady(false);setStorageError("");
    if(!account){setStorageError("Не удалось определить учётную запись. Повторите вход для сохранения пакета.");return()=>{alive.current=false;};}
    if(!navigator.locks){setStorageError("Этот браузер не поддерживает безопасное восстановление пакета. Откройте админку в актуальном браузере.");return()=>{alive.current=false;};}
    const timer=setTimeout(()=>{if(alive.current&&!controller.signal.aborted)setStorageError("Пакет открыт в другой вкладке. Закройте её; эта страница продолжит загрузку автоматически.");},5000);
    void navigator.locks.request(`gramly:circles:bulk:${account}`,{signal:controller.signal},async()=>{
      const held=new Promise<void>(resolve=>{release=resolve;});
      try{
        const stored=await loadBulkDraft<unknown>(account);
        if(controller.signal.aborted)return;
        const next=stored?resumeBulkDraft(checkedBulkDraft(stored)):emptyBulkDraft(initialAuthor);
        if(stored)await saveBulkDraft(account,next);
        if(controller.signal.aborted)return;
        display(next);setOpened(!!stored||!!initialAuthor);setStorageError("");setReady(true);
      }catch(cause){if(alive.current)setStorageError(message(cause));}
      finally{clearTimeout(timer);}
      await held;await operation.current.catch(()=>{});await cancellation.current.catch(()=>{});
    }).catch(cause=>{if(alive.current&&!controller.signal.aborted)setStorageError(message(cause));});
    return()=>{alive.current=false;clearTimeout(timer);controller.abort();abort.current?.abort();release();callbacks.current.retained(false);callbacks.current.dirty(false);};
  },[account,version]);
  useEffect(()=>{const pending=draft.rows.length>0;callbacks.current.dirty(pending);callbacks.current.retained(pending&&!storageError);},[draft.rows.length,storageError]);
  const options=new Map<number,BulkAuthor>();
  for(const author of [draft.common.author,...draft.rows.map(row=>row.author),...(authors.data?.items??[])])if(author)options.set(author.id,author);
  function authorSelect(value:BulkAuthor|undefined,label:string,onChange:(author?:BulkAuthor)=>void,disabled=false,fieldError?:string,id?:string){
    return <label>{label}<select aria-label={label} value={String(value?.id??"")} disabled={disabled} aria-invalid={!!fieldError} aria-describedby={fieldError?id:undefined}
      onChange={event=>onChange(options.get(Number(event.target.value)))}><option value="">Выберите автора</option>
      {[...options.values()].map(author=><option key={author.id} value={author.id}>{author.name}</option>)}</select>
      {fieldError&&<span className="circles-bulk-error" id={id}>{fieldError}</span>}</label>;
  }
  function common<K extends keyof BulkDraft["common"]>(field:K,value:BulkDraft["common"][K]){
    setCommonErrors(errors=>({...errors,[field]:undefined}));change({...current.current,common:{...current.current.common,[field]:value}});
  }
  function firstError(key?:string){setErrorTarget(key??"");}
  useEffect(()=>{
    if(errorTarget===null||busy||confirmation)return;
    const region=errorTarget?panel.current?.querySelector(`[data-bulk-row="${CSS.escape(errorTarget)}"]`):panel.current;
    const field=region?.querySelector<HTMLElement>('[aria-invalid="true"]');
    if(field&&!field.matches(":disabled")){field.focus();setErrorTarget(null);}
  },[errorTarget,busy,confirmation,page,draft]);
  async function addFiles(files:File[]){
    const invalid=files.filter(file=>!file.size||file.size>40*1024*1024);
    setFileError(invalid.map(file=>`${file.name}: ${file.size ? "больше 40 МБ" : "пустой файл"}.`).join(" "));
    files=files.filter(file=>file.size>0&&file.size<=40*1024*1024);
    if(!files.length)return;
    setBusy(true);persisting.current=true;setError("");callbacks.current.dirty(true);callbacks.current.retained(false);
    const next=addBulkRows(current.current,files,mutationKey);
    try{
      // A queued row promises recovery only after its actual bytes commit locally.
      await saveBulkDraft(account!,next);display(next);if(alive.current)setStorageError("");
      setPage(Math.ceil(next.rows.length/BULK_PAGE_SIZE));
    }catch(cause){display(next);if(alive.current)setStorageError(message(cause));}
    finally{persisting.current=false;if(alive.current)setBusy(false);}
  }
  function prepareUpload(){
    const next={...current.current,rows:current.current.rows.map(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded&&!row.attempt?
      {...row,errors:validateBulkRow(row)}:row)};
    change(next);
    const valid=next.rows.filter(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded&&(row.attempt||!Object.keys(row.errors??{}).length));
    if(!valid.length){setError("Нет выбранных строк без ошибок. Исправьте отмеченные поля.");const index=next.rows.findIndex(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded&&Object.keys(row.errors??{}).length);if(index>=0){setPage(Math.floor(index/BULK_PAGE_SIZE)+1);firstError(next.rows[index].uploadKey);}return;}
    setError("");setConfirmation("upload");
  }
  async function upload(){
    setConfirmation(null);setBusy(true);setError("");storageBlocked.current=false;stop.current=false;
    const keys=current.current.rows.filter(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded&&(row.attempt||!Object.keys(validateBulkRow(row)).length)).map(row=>row.uploadKey);
    let changed=false;
    try{for(const key of keys){
      if(stop.current)break;
      const controller=new AbortController();abort.current=controller;activeKey.current=key;
      let row=current.current.rows.find(item=>item.uploadKey===key);
      if(!row||row.cancelPending||removing.current.has(key)||row.clipId||row.excluded||!row.selected)continue;
      try{
        row={...row,started:true,status:row.mediaId?"saving":"uploading",error:undefined,errors:{}};
        await checkpoint({...current.current,rows:current.current.rows.map(item=>item.uploadKey===key?row!:item)});
        if(removing.current.has(key)||stop.current)continue;
        if(!row.mediaId){
          const body=new FormData();body.append("file",row.file);
          const media=await partnersApi<{id:string}>(circleUploadPath(row.crop),{method:"POST",body,signal:controller.signal,headers:{"Idempotency-Key":row.uploadKey,"X-Circles-Save-Key":row.saveKey}},true);
          row={...row,mediaId:media.id,status:"saving"};
          await checkpoint({...current.current,rows:current.current.rows.map(item=>item.uploadKey===key?row!:item)});
        }
        if(removing.current.has(key)||stop.current)continue;
        row={...row,attempt:row.attempt??clipPayload(row)};
        await checkpoint({...current.current,rows:current.current.rows.map(item=>item.uploadKey===key?row!:item)});
        if(removing.current.has(key)||stop.current)continue;
        const result=await partnersApi<{id:number|string}>("/circles/clips",{method:"POST",body:JSON.stringify(row.attempt),signal:controller.signal,headers:{"Idempotency-Key":row.saveKey}},true);
        if(!result.id)throw new Error("Ответ сервера не подтвердил сохранение. Повторите сверку этой строки.");
        row={...row,clipId:result.id,status:"success",selected:false,error:undefined};changed=true;
        await checkpoint({...current.current,rows:current.current.rows.map(item=>item.uploadKey===key?row!:item)});
      }catch(cause){
        if(removing.current.has(key))continue;
        // A timeout may follow a committed save. Keep its exact request/key for reconciliation.
        const rejected=cause instanceof PartnersError&&[400,401,403,404,422].includes(cause.status);
        const safeToEdit=rejected&&!row.saveUncertain;
        const rejectedFile=!row.mediaId&&!row.attempt&&cause instanceof PartnersError&&[400,413,415,422].includes(cause.status);
        row={...row,status:controller.signal.aborted?"interrupted":"error",attempt:safeToEdit?undefined:row.attempt,saveUncertain:row.saveUncertain||!!row.attempt&&!rejected,rejectedFile,error:message(cause)};
        try{await checkpoint({...current.current,rows:current.current.rows.map(item=>item.uploadKey===key?row!:item)});}
        catch{break;}
        if(stop.current||storageBlocked.current)break;
      }
    }}finally{if(alive.current){setBusy(false);if(changed)callbacks.current.done();
      const invalid=current.current.rows.findIndex(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded&&Object.keys(row.errors??{}).length);
      if(invalid>=0){setPage(Math.floor(invalid/BULK_PAGE_SIZE)+1);firstError(current.current.rows[invalid].uploadKey);}
    }abort.current=null;activeKey.current=null;}
  }
  async function removeRows(keys:string[],closeAfter=false){
    if(removingBusy)return;
    setRemovingBusy(true);setError("");setRemoveTarget(null);setInterrupt(false);
    if(closeAfter)stop.current=true;
    for(const key of keys)removing.current.add(key);
    if(closeAfter||keys.includes(activeKey.current??""))abort.current?.abort();
    const pending=current.current.rows.filter(row=>keys.includes(row.uploadKey));
    let changed=false,failed=false;
    try{await checkpoint({...current.current,rows:current.current.rows.map(row=>keys.includes(row.uploadKey)?{...row,cancelPending:true}:row)});
    for(const row of pending){
      try{
        if(row.started&&!row.clipId){
          const result=await partnersApi<{status:string;clip_id?:number}>(`/media/circle-uploads/${row.saveKey}/cancel`,
            {method:"POST",body:JSON.stringify({upload_key:row.uploadKey}),headers:{"Idempotency-Key":`cancel-${row.saveKey}`}},true);
          if(!["saved","cancelled"].includes(result.status))throw new Error("Сервер не подтвердил отмену");
          changed ||= result.status==="saved";
        }
        await checkpoint({...current.current,rows:current.current.rows.filter(item=>item.uploadKey!==row.uploadKey)});
      }catch(cause){failed=true;changeRow(row.uploadKey,item=>({...item,cancelPending:true,status:"interrupted",error:`Отмена не подтверждена: ${message(cause)}. Повторите удаление; загрузка этой строки заблокирована.`}));}
    }
    await pruneBulkFiles(account!);
    if(closeAfter){
      await operation.current.catch(()=>{});
      if(!failed){await closeBulkDraft(account!);display(emptyBulkDraft(initialAuthor));setOpened(false);setPage(1);}
    }
    }catch(cause){setError(message(cause));}
    finally{for(const key of keys)removing.current.delete(key);setRemovingBusy(false);if(changed)callbacks.current.done();}
  }
  function requestRemove(row:BulkRow){
    if(current.current.rows.some(item=>item.selected&&item.uploadKey!==row.uploadKey))setRemoveTarget(row.uploadKey);
    else cancellation.current=removeRows([row.uploadKey]);
  }
  async function close(){
    if(current.current.rows.some(row=>!row.clipId&&!row.excluded)||busy)return;
    setBusy(true);try{await closeBulkDraft(account!);display(emptyBulkDraft(initialAuthor));setOpened(false);setConfirmation(null);setPage(1);}
    catch(cause){setStorageError(message(cause));}finally{if(alive.current)setBusy(false);}
  }
  const completed=draft.rows.filter(row=>!!row.clipId).length,excluded=draft.rows.filter(row=>row.excluded).length;
  const selected=draft.rows.filter(row=>row.selected&&!row.cancelPending&&!row.clipId&&!row.excluded);
  const valid=selected.filter(row=>row.attempt||!Object.keys(validateBulkRow(row)).length);
  const totalPages=Math.max(1,Math.ceil(draft.rows.length/BULK_PAGE_SIZE)),visiblePage=Math.min(page,totalPages);
  const visible=draft.rows.slice((visiblePage-1)*BULK_PAGE_SIZE,visiblePage*BULK_PAGE_SIZE);
  const disabled=!ready||busy||removingBusy||!!storageError||!canPrice;
  return <section ref={panel} className="circles-bulk" aria-label="Массовая загрузка кружков">
    {storageError&&<ErrorNotice error={storageError} retry={()=>{
      if(ready){operation.current=checkpoint(current.current).catch(()=>{});}else reload(value=>value+1);
    }}/>}
    {!ready&&!storageError&&<Loading/>}
    {!opened&&<Button type="button" variant="outline" disabled={!ready} onClick={()=>setOpened(true)}>Загрузить несколько кружков</Button>}
    {opened&&<>
      <header className="circles-bulk-heading"><div><h3>Загрузить несколько кружков</h3>
        <p>Параметры каждого видео можно изменить до отправки. Файлы и незавершённый пакет сохраняются в этом браузере для вашей учётной записи.</p></div>
        <span role="status">Сохранено {completed} · исключено {excluded} · всего {draft.rows.length}</span></header>
      {!canPrice&&<ErrorNotice error="Для массовой загрузки нужны права редактирования контента и управления ценами: все три цены обязательны. Обратитесь к администратору прав."/>}
      <form noValidate className="circles-bulk-author-search" onSubmit={event=>{event.preventDefault();setQuery(search.trim());setAuthorPage(1);}}>
        <label>Найти автора для загрузки<input type="search" value={search} maxLength={64} onChange={event=>setSearch(event.target.value)}/></label>
        <Button type="submit" variant="outline">Найти автора</Button>
        {(search||query)&&<Button type="button" variant="ghost" onClick={()=>{setSearch("");setQuery("");setAuthorPage(1);}}>Сбросить поиск</Button>}
      </form>
      {authors.error&&<ErrorNotice error={authors.error} retry={authors.reload}/>}
      {authors.busy&&<p role="status">Загружаем авторов…</p>}
      {(authorPage>1||authors.data?.has_more)&&<div className="partners-actions">
        <Button variant="outline" disabled={authorPage===1} onClick={()=>setAuthorPage(value=>value-1)}>Предыдущие авторы</Button>
        <Button variant="outline" disabled={!authors.data?.has_more} onClick={()=>setAuthorPage(value=>value+1)}>Следующие авторы</Button></div>}
      <div className="circles-bulk-default">{authorSelect(draft.common.author,"Автор по умолчанию",author=>common("author",author),disabled,commonErrors.author,"bulk-common-author-error")}
        <p>Для новых файлов. Чтобы изменить автора в уже добавленных строках, отметьте «Автор» ниже и примените параметры.</p></div>
      <fieldset disabled={disabled} className="circles-bulk-common"><legend>Общие параметры</legend>
        <p>Отметьте только поля, которые нужно изменить. Остальные значения строк сохранятся.</p>
        <div className="circles-bulk-field-options">{fields.map(field=><label key={field}><input type="checkbox" checked={draft.fields.includes(field)} onChange={event=>change({...current.current,fields:event.target.checked?[...current.current.fields,field]:current.current.fields.filter(value=>value!==field)})}/>{BULK_FIELD_LABELS[field]}</label>)}</div>
        <CirclesRichField name="bulk-common-title" label="Общее название и образец оформления" initial="" content={draft.common.title}
          required={false} onValueChange={value=>common("title",value)} limit={128} catalog={emojis.data??undefined} dirty={()=>{}}
          invalid={!!(commonErrors.title||commonErrors.formatting)} errorId="bulk-common-title-error"/>
        {(commonErrors.title||commonErrors.formatting)&&<p className="circles-bulk-error" id="bulk-common-title-error">{commonErrors.title||commonErrors.formatting}</p>}
        <div className="circles-bulk-values">{([['usd','Crypto Pay, USD'],['stars','Stars'],['rub','Цена, ₽'],['order','Порядок в ленте']] as const).map(([field,label])=><label key={field}>{label}<input aria-label={label} inputMode={field==='stars'||field==='order'?'numeric':'decimal'} value={draft.common[field]} maxLength={16}
          onChange={event=>common(field,event.target.value)} aria-invalid={!!commonErrors[field]} aria-describedby={commonErrors[field]?`bulk-common-${field}-error`:undefined}/>
          {commonErrors[field]&&<span className="circles-bulk-error" id={`bulk-common-${field}-error`}>{commonErrors[field]}</span>}</label>)}
          <label>Состояние<select aria-label="Состояние" value={draft.common.state} onChange={event=>common("state",event.target.value as BulkState)}>{Object.entries(states).map(([value,label])=><option key={value} value={value}>{label}</option>)}</select></label>
          <label>Применить к<select aria-label="Применить к" value={draft.scope} onChange={event=>change({...current.current,scope:event.target.value as BulkDraft['scope']})}><option value="all">Всем ожидающим строкам</option><option value="selected">Отмеченным строкам</option></select></label></div>
        <Button type="button" variant="outline" disabled={!draft.fields.length||!bulkTargets(draft).length} onClick={()=>{
          const errors=validateBulkCommon(current.current);setCommonErrors(errors);if(Object.keys(errors).length){firstError();return;}setConfirmation("apply");
        }}>Применить параметры</Button>
      </fieldset>
      {persisting.current&&<p role="status">Сохраняем файлы в этом браузере. Дождитесь появления строк перед выходом.</p>}
      <label className="circles-bulk-files">Добавить видео<input ref={fileInput} type="file" accept="video/*" multiple disabled={disabled} aria-invalid={!!fileError} aria-describedby={fileError?"bulk-files-error":undefined} onChange={event=>{
        const files=Array.from(event.target.files??[]);event.target.value="";if(files.length)operation.current=addFiles(files);
      }}/></label>
      {fileError&&<p className="circles-bulk-error" id="bulk-files-error" role="alert">{fileError} Эти файлы не добавлены; остальные приняты.</p>}
      <p>До 40 МБ на файл. Форматы и обработка видео прежние. По умолчанию — черновик; все три цены обязательны.</p>
      {error&&<ErrorNotice error={error}/>}
      {draft.rows.filter(row=>row.uploadKey===framing).map(row=><section key={row.uploadKey} ref={framingPanel} tabIndex={-1} aria-label={`Область: ${row.file.name}`}>
        <h4>{row.file.name}</h4>
        <CircleVideoCrop file={row.file} value={frameDraft} disabled={disabled||!!row.started}
          onChange={setFrameDraft}/>
        <div className="partners-actions"><Button type="button" disabled={disabled} onClick={()=>{changeRow(row.uploadKey,item=>({...item,crop:frameDraft}));setFraming(null);}}>Сохранить область файла</Button>
        <Button type="button" variant="outline" onClick={()=>setFraming(null)}>Отмена настройки области</Button></div>
      </section>)}
      {!!draft.rows.length&&<>
        <label className="circles-bulk-select"><input type="checkbox" disabled={!ready||!!storageError||removingBusy} checked={draft.rows.length>0&&draft.rows.every(row=>row.selected)}
          onChange={event=>change({...current.current,rows:current.current.rows.map(row=>({...row,selected:event.target.checked}))})}/>Выбрать все строки</label>
        <div className="circles-bulk-table-scroll" tabIndex={0} role="region" aria-label="Файлы и параметры кружков">
          <table className="circles-bulk-table"><thead><tr>{['Выбор','Исходный файл','Название','Оформление','Автор','Crypto Pay, USD','Stars','Цена, ₽','Порядок','Состояние','Результат'].map(label=><th scope="col" key={label}>{label}</th>)}</tr></thead>
            <tbody>{visible.map((row,localIndex)=>{const index=(visiblePage-1)*BULK_PAGE_SIZE+localIndex;const locked=!editableBulkRow(row)||disabled;
              const replace=(next:BulkRow)=>changeRow(row.uploadKey,()=>next);
              return <tr key={row.uploadKey} data-bulk-row={row.uploadKey}>
                <td data-label="Выбор"><label className="circles-bulk-row-select"><input type="checkbox" aria-label={`Выбрать файл ${row.file.name}`} checked={row.selected} disabled={!ready||!!storageError||removingBusy} onChange={event=>replace({...row,selected:event.target.checked})}/></label></td>
                <td data-label="Исходный файл"><strong tabIndex={row.errors?.file?0:undefined} aria-invalid={!!row.errors?.file} aria-describedby={row.errors?.file?`${row.uploadKey}-file-error`:undefined}>{row.file.name}</strong><small>{(row.file.size/1024/1024).toFixed(1)} МБ</small>{row.errors?.file&&<p className="circles-bulk-error" id={`${row.uploadKey}-file-error`}>{row.errors.file}</p>}
                  {!row.started&&!row.clipId&&<><Button variant="outline" type="button" disabled={disabled} onClick={()=>{setFrameDraft(row.crop);setFraming(row.uploadKey);}} aria-label={`Выбрать область ${row.file.name}`}>Выбрать область</Button>
                  </>}
                  <Button variant="ghost" type="button" disabled={!ready||!!storageError||persisting.current||removingBusy}
                    aria-label={`Удалить из загрузки ${row.file.name}`} onClick={()=>requestRemove(row)}>Удалить из загрузки</Button>
                  {row.crop&&<small>Выбрана область · {row.crop.zoom.toFixed(2)}×</small>}</td>
                <BulkTitle row={row} index={index} disabled={locked} catalog={emojis.data??undefined} change={next=>{if(!locked)replace(next);}}/>
                <td data-label="Автор">{authorSelect(row.author,`Автор кружка ${index+1}`,author=>replace({...row,author,errors:{...row.errors,author:undefined}}),locked,row.errors?.author,`${row.uploadKey}-author-error`)}</td>
                {([['usd','Цена USD'],['stars','Цена Stars'],['rub','Цена ₽'],['order','Порядок']] as const).map(([field,label])=><td key={field} data-label={label}><label>{label} кружка {index+1}<input value={row[field]} maxLength={16} inputMode={field==='stars'||field==='order'?'numeric':'decimal'} disabled={locked}
                  aria-invalid={!!row.errors?.[field]} aria-describedby={row.errors?.[field]?`${row.uploadKey}-${field}-error`:undefined} onChange={event=>replace({...row,[field]:event.target.value,errors:{...row.errors,[field]:undefined}})}/></label>
                  {row.errors?.[field]&&<p className="circles-bulk-error" id={`${row.uploadKey}-${field}-error`}>{row.errors[field]}</p>}</td>)}
                <td data-label="Состояние"><label>Состояние кружка {index+1}<select aria-label={`Состояние кружка ${index+1}`} value={row.state} disabled={locked} aria-invalid={!!row.errors?.state} aria-describedby={row.errors?.state?`${row.uploadKey}-state-error`:undefined} onChange={event=>replace({...row,state:event.target.value as BulkState,errors:{...row.errors,state:undefined}})}>{Object.entries(states).map(([value,label])=><option key={value} value={value}>{label}</option>)}</select></label>{row.errors?.state&&<p className="circles-bulk-error" id={`${row.uploadKey}-state-error`}>{row.errors.state}</p>}</td>
                <td data-label="Результат" className="circles-bulk-status"><span role="status">{statusText[row.status]}</span>{row.error&&<p role="alert">{row.error}</p>}{row.rejectedFile&&!row.excluded&&!row.mediaId&&!row.attempt&&<Button type="button" variant="outline" disabled={busy||!!storageError} onClick={()=>setExclude(row.uploadKey)}>Исключить отклонённый файл</Button>}{row.attempt&&!row.clipId&&<small>Параметры закреплены до сверки результата. Повтор не создаст второй кружок.</small>}{row.clipId&&<small>№ {row.clipId}</small>}</td>
              </tr>;
            })}</tbody></table></div>
        {totalPages>1&&<nav className="partners-actions" aria-label="Страницы пакета"><Button variant="outline" disabled={visiblePage===1} onClick={()=>setPage(visiblePage-1)}>Назад по файлам</Button><span>{visiblePage} / {totalPages}</span><Button variant="outline" disabled={visiblePage===totalPages} onClick={()=>setPage(visiblePage+1)}>Далее по файлам</Button></nav>}
        <div className="circles-bulk-actions"><Button type="button" variant="outline" disabled={!ready||persisting.current||removingBusy} onClick={()=>setInterrupt(true)}>Прервать обработку</Button><Button type="button" disabled={disabled||!selected.length} onClick={prepareUpload}>{busy?'Загружаем…':draft.rows.some(row=>row.error)?'Повторить выбранные незавершённые':'Загрузить выбранные'}</Button>
          {completed+excluded===draft.rows.length&&<Button type="button" variant="outline" disabled={busy||!!storageError} onClick={()=>setConfirmation("close")}>Закрыть завершённый пакет</Button>}</div>
        <p aria-live="polite">Выбрано: {selected.length}. Готово к отправке: {valid.length}. Успешные и исключённые строки повторно не загружаются.</p>
      </>}
      {interrupt&&<Confirm title="Прервать обработку пакета?" busy={removingBusy} cancelLabel="Продолжить обработку" confirmLabel="Прервать обработку"
        onCancel={()=>setInterrupt(false)} onConfirm={()=>{cancellation.current=removeRows(current.current.rows.map(row=>row.uploadKey),true);}}>
        <p>Новые файлы не начнут обработку. Незавершённые загрузки отменятся, уже сохранённые кружки останутся в каталоге.</p></Confirm>}
      {removeTarget&&<Confirm title="Удалить строки из загрузки?" busy={removingBusy} confirmLabel="Все отмеченные" onCancel={()=>setRemoveTarget(null)}
        onConfirm={()=>{cancellation.current=removeRows([...new Set([removeTarget,...current.current.rows.filter(row=>row.selected).map(row=>row.uploadKey)])]);}}>
        <p>Сохранённые кружки останутся в каталоге. Удаляются строки пакета и незавершённые загрузки.</p>
        <Button type="button" variant="outline" disabled={removingBusy} onClick={()=>{cancellation.current=removeRows([removeTarget]);}}>Только эту строку</Button>
      </Confirm>}
      {emojis.error&&<ErrorNotice error={emojis.error} retry={emojis.reload}/>}
      {exclude&&<Confirm title="Исключить отклонённый файл?" busy={false} onCancel={()=>setExclude(null)} confirmLabel="Исключить файл" onConfirm={()=>{
        changeRow(exclude,row=>row.rejectedFile&&!row.mediaId&&!row.attempt?{...row,excluded:true,selected:false,status:"excluded"}:row);setExclude(null);
      }}><p>{draft.rows.find(row=>row.uploadKey===exclude)?.file.name} отклонён обработчиком видео. Кружок не создавался. Строка и локальный файл останутся до подтверждённого закрытия обработанного пакета; серверные данные не удаляются.</p></Confirm>}
      {confirmation&&<Confirm title={confirmation==='apply'?'Применить выбранные параметры?':confirmation==='upload'?'Загрузить выбранные кружки?':'Закрыть завершённый пакет?'} busy={busy}
        onCancel={()=>setConfirmation(null)} onConfirm={()=>{
          if(confirmation==='apply'){change(applyBulkValues(current.current));setConfirmation(null);}
          else if(confirmation==='upload')operation.current=upload();else operation.current=close();
        }} confirmLabel={confirmation==='apply'?'Применить':confirmation==='upload'?'Загрузить':'Закрыть пакет'}>
        <p>{confirmation==='apply'?`${draft.fields.map(field=>BULK_FIELD_LABELS[field]).join(', ')} — ${bulkTargets(draft).length} строк. Остальные поля сохранятся.`:
          confirmation==='upload'?`Будут отправлены ${valid.length} строк. Строки с ошибками (${selected.length-valid.length}) останутся в пакете. Публикация соответствует состоянию каждой строки.`:
          'Пакет обработан: кружки сохранены, подтверждённо исключённые файлы пропущены. Временные файлы и параметры пакета будут удалены только из этого браузера.'}</p>
      </Confirm>}
    </>}
  </section>;
}
