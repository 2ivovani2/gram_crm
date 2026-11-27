import React, {useEffect, useRef, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import "./circles-video-crop.css";

export type CircleCrop = {x:number;y:number;zoom:number};
const centered:CircleCrop={x:0.5,y:0.5,zoom:1};
export function validCircleCrop(value:unknown):value is CircleCrop {
  if(!value||typeof value!=="object")return false;
  const crop=value as CircleCrop;
  return Object.keys(crop).length===3&&[crop.x,crop.y,crop.zoom].every(v=>typeof v==="number"&&Number.isFinite(v))&&
    crop.x>=0&&crop.x<=1&&crop.y>=0&&crop.y<=1&&crop.zoom>=1&&crop.zoom<=4;
}
export function circleUploadPath(crop?:CircleCrop){
  return "/media?kind=circle"+(crop?`&crop=${encodeURIComponent(JSON.stringify(crop))}`:"");
}
const clamp=(value:number)=>Math.round(Math.max(0,Math.min(1,value))*10000)/10000;

/** Shared original-file framing for single uploads and one selected bulk row. */
export function CircleVideoCrop({file,value,onChange,disabled=false}:{file:File;value?:CircleCrop;onChange:(crop?:CircleCrop)=>void;disabled?:boolean}){
  const [url,setURL]=useState(""),[dimensions,setDimensions]=useState([0,0]),[failed,setFailed]=useState(false),[playing,setPlaying]=useState(false);
  const video=useRef<HTMLVideoElement>(null);
  const drag=useRef<{id:number;x:number;y:number;crop:CircleCrop}|null>(null);
  useEffect(()=>{
    const source=URL.createObjectURL(file);setURL(source);setDimensions([0,0]);setFailed(false);setPlaying(false);
    return()=>URL.revokeObjectURL(source);
  },[file]);
  const crop=value??centered,minimum=Math.min(...dimensions),ready=minimum>0&&!failed;
  const width=ready?dimensions[0]/minimum*crop.zoom:1,height=ready?dimensions[1]/minimum*crop.zoom:1;
  function change(next:CircleCrop){if(!disabled&&ready)onChange(next);}
  return <fieldset className="circles-video-crop" disabled={disabled}>
    <legend>Область кружка</legend>
    <p>Переместите видео и увеличьте масштаб, чтобы убрать чёрные поля. Круг показывает видимую часть в Telegram.</p>
    <div className="circles-crop-frame" data-ready={ready} onPointerDown={event=>{
      if(!ready||disabled||event.button!==0)return;
      event.currentTarget.setPointerCapture(event.pointerId);
      drag.current={id:event.pointerId,x:event.clientX,y:event.clientY,crop};
    }} onPointerMove={event=>{
      const start=drag.current;if(!start||start.id!==event.pointerId)return;
      const size=event.currentTarget.getBoundingClientRect().width;
      change({...start.crop,x:width>1?clamp(start.crop.x-(event.clientX-start.x)/(size*(width-1))):0.5,
        y:height>1?clamp(start.crop.y-(event.clientY-start.y)/(size*(height-1))):0.5});
    }} onPointerUp={()=>{drag.current=null;}} onPointerCancel={()=>{drag.current=null;}}>
      {url&&<video key={url} ref={video} src={url} muted playsInline preload="auto" aria-label="Выбор области исходного видео"
        style={{width:`${width*100}%`,height:`${height*100}%`,left:`${-(width-1)*crop.x*100}%`,top:`${-(height-1)*crop.y*100}%`}}
        onLoadedMetadata={event=>{
          const node=event.currentTarget;setDimensions([node.videoWidth,node.videoHeight]);
          // Safari may load metadata without painting a frame until the first seek.
          if(Number.isFinite(node.duration)&&node.duration>0)node.currentTime=Math.min(.1,node.duration/2);
        }}
        onError={()=>setFailed(true)} onPlay={()=>setPlaying(true)} onPause={()=>setPlaying(false)} onEnded={()=>setPlaying(false)}/>}
      <div className="circles-crop-guide" aria-hidden="true"/>
    </div>
    {!ready&&<p role="status">{failed?"Браузер не воспроизводит исходник. Можно оставить автоматическую обрезку или выбрать MP4/H.264 для ручной настройки.":"Загружаем предпросмотр исходника…"}</p>}
    <div className="partners-actions">
      <Button type="button" variant="outline" disabled={!ready||disabled} onClick={()=>{
        const node=video.current;if(node)if(node.paused)void node.play().catch(()=>setFailed(true));else node.pause();
      }}>{playing?"Пауза":"Посмотреть область"}</Button>
      <Button type="button" variant="ghost" disabled={!value||disabled} onClick={()=>onChange(undefined)}>Автоматическая обрезка</Button>
    </div>
    <label>Масштаб · {crop.zoom.toFixed(2)}×<input type="range" min="1" max="4" step="0.01" value={crop.zoom} disabled={!ready||disabled}
      onChange={event=>change({...crop,zoom:Number(event.target.value)})}/></label>
    <label>По горизонтали<input type="range" min="0" max="1" step="0.01" value={crop.x} disabled={!ready||disabled||width<=1}
      onChange={event=>change({...crop,x:Number(event.target.value)})}/></label>
    <label>По вертикали<input type="range" min="0" max="1" step="0.01" value={crop.y} disabled={!ready||disabled||height<=1}
      onChange={event=>change({...crop,y:Number(event.target.value)})}/></label>
    <small role="status">{value?"Выбранная область будет применена при обработке.":"Сейчас используется автоматическая обрезка по центру."}</small>
  </fieldset>;
}
