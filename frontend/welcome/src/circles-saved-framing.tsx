import React,{useRef,useState} from "react";
import {Button} from "@santi020k/lumen-react";
import {CircleCrop,CircleVideoCrop} from "./circles-video-crop";
import {mutationKey,partnersApi} from "./partners/api";
import {ErrorNotice,Loading} from "./partners/shared";

type Framing={id:string;source_url:string;preview_url:string;crop?:CircleCrop;legacy_source:boolean;
  duration_seconds:number;size_bytes:number;was_trimmed:boolean};
export function CirclesSavedFraming({clipId,disabled,onSaved,onDirty}:{clipId:number|string;disabled:boolean;
  onSaved:(media:Framing)=>void;onDirty:()=>void}){
  const [data,setData]=useState<Framing>(),[crop,setCrop]=useState<CircleCrop>(),[opened,setOpened]=useState(false);
  const [busy,setBusy]=useState(false),[error,setError]=useState("");
  const attempt=useRef<{key:string;body:string}|undefined>(undefined);
  async function open(){
    setOpened(true);setBusy(true);setError("");
    try{const value=await partnersApi<Framing>(`/media/circles/${clipId}/framing`,{},true);
      setData(value);setCrop(value.crop);attempt.current=undefined;
    }catch(cause){setError(cause instanceof Error?cause.message:"Не удалось открыть исходник");}
    finally{setBusy(false);}
  }
  async function save(){
    if(!data||busy)return;
    const body=JSON.stringify({expected_media_id:data.id,crop:crop??{x:.5,y:.5,zoom:1,mode:"auto",rotation:0}});
    if(attempt.current?.body!==body)attempt.current={key:mutationKey(),body};
    setBusy(true);setError("");
    try{const value=await partnersApi<Framing>(`/media/circles/${clipId}/framing`,{method:"PUT",body,
      headers:{"Idempotency-Key":attempt.current.key}},true,120000);
      setData(value);onSaved(value);setOpened(false);attempt.current=undefined;
    }catch(cause){setError(cause instanceof Error?cause.message:"Не удалось сохранить область");}
    finally{setBusy(false);}
  }
  return <section aria-label="Кадрирование сохранённого кружка">
    {!opened?<Button type="button" variant="outline" disabled={disabled} onClick={()=>void open()}>Изменить область и поворот</Button>:<>
      {busy&&!data&&<Loading/>}
      {data&&<>{data.legacy_source&&<p role="note">Для старого кружка доступна только сохранённая версия. Ранее обрезанные края восстановить нельзя; следующие изменения выполняются из этой версии без повторного сжатия исходника.</p>}
        <CircleVideoCrop source={data.source_url} value={crop} disabled={busy||disabled} onChange={value=>{setCrop(value);onDirty();}}/>
        <p>Замена сохранит карточку, цены и покупки. До завершения доступно прежнее видео.</p>
        <div className="partners-actions"><Button type="button" disabled={busy||disabled} onClick={()=>void save()}>{busy?"Обрабатываем…":"Сохранить область"}</Button>
          <Button type="button" variant="outline" disabled={busy} onClick={()=>{setOpened(false);setError("");}}>Отмена кадрирования</Button></div>
      </>}
      {error&&<ErrorNotice error={error} retry={!data?()=>void open():undefined}/>}
    </>}
  </section>;
}
