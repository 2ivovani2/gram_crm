import React, {useEffect, useRef, useState} from "react";
import {Button} from "@santi020k/lumen-react";
import "./circles-video-crop.css";
import {automaticCrop, CircleCrop, clamp, cropGeometry, detectFrameBounds, resetRotation, rotateCrop} from "./circles-video-framing";
export {circleUploadPath, validCircleCrop} from "./circles-video-framing";
export type {CircleCrop} from "./circles-video-framing";

/** Shared original-file framing for single uploads and one selected bulk row. */
export function CircleVideoCrop({file,source,value,onChange,disabled=false}:{file?:File;source?:string;value?:CircleCrop;onChange:(crop?:CircleCrop)=>void;disabled?:boolean}){
  const [url,setURL]=useState(""),[dimensions,setDimensions]=useState([0,0]),[failed,setFailed]=useState(false),[playing,setPlaying]=useState(false);
  const video=useRef<HTMLVideoElement>(null);
  const drag=useRef<{id:number;x:number;y:number;crop:CircleCrop}|null>(null);
  useEffect(()=>{
    const url=file?URL.createObjectURL(file):source??"";setURL(url);setDimensions([0,0]);setFailed(false);setPlaying(false);
    return()=>{if(file)URL.revokeObjectURL(url);};
  },[file,source]);
  const ready=Math.min(...dimensions)>0&&!failed;
  const geometry=cropGeometry(dimensions[0]||1,dimensions[1]||1,value),crop=geometry.crop;
  const width=geometry.bw/geometry.size,height=geometry.bh/geometry.size;
  function change(next:CircleCrop){if(!disabled&&ready)onChange({...next,mode:"manual"});}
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
        style={{width:`${dimensions[0]/geometry.size*100}%`,height:`${dimensions[1]/geometry.size*100}%`,
          left:`${(geometry.width/2-geometry.x)/geometry.size*100}%`,top:`${(geometry.height/2-geometry.y)/geometry.size*100}%`,
          transform:`translate(-50%,-50%) rotate(${crop.rotation??0}deg)`}}
        onLoadedMetadata={event=>{
          const node=event.currentTarget;setDimensions([node.videoWidth,node.videoHeight]);
          // Safari may load metadata without painting a frame until the first seek.
          if(Number.isFinite(node.duration)&&node.duration>0)node.currentTime=Math.min(.1,node.duration/2);
        }}
        onSeeked={event=>{
          if(disabled||value?.bounds||(value&&value.mode!=="auto"))return;
          const node=event.currentTarget,canvas=document.createElement("canvas");
          const scale=Math.min(1,256/Math.max(node.videoWidth,node.videoHeight));
          canvas.width=Math.max(1,Math.round(node.videoWidth*scale));canvas.height=Math.max(1,Math.round(node.videoHeight*scale));
          try{const ctx=canvas.getContext("2d",{willReadFrequently:true});if(!ctx)return;
            ctx.drawImage(node,0,0,canvas.width,canvas.height);
            const bounds=detectFrameBounds(ctx.getImageData(0,0,canvas.width,canvas.height).data,canvas.width,canvas.height);
            if(bounds)onChange({...automaticCrop,...value,bounds});
          }catch{/* Unsupported source decoding leaves the bounded server fallback available. */}
        }}
        onError={()=>setFailed(true)} onPlay={()=>setPlaying(true)} onPause={()=>setPlaying(false)} onEnded={()=>setPlaying(false)}/>}
      <div className="circles-crop-guide" aria-hidden="true"/>
    </div>
    {!ready&&<p role="status">{failed?"Браузер не воспроизводит исходник. Можно оставить автоматическую обрезку или выбрать MP4/H.264 для ручной настройки.":"Загружаем предпросмотр исходника…"}</p>}
    <div className="partners-actions">
      <Button type="button" variant="outline" disabled={!ready||disabled} onClick={()=>{
        const node=video.current;if(node)if(node.paused)void node.play().catch(()=>setFailed(true));else node.pause();
      }}>{playing?"Пауза":"Посмотреть область"}</Button>
      <Button type="button" variant="ghost" disabled={!value||disabled} onClick={()=>onChange({...automaticCrop,rotation:crop.rotation,bounds:crop.bounds})}>Автоматическая обрезка</Button>
    </div>
    <div className="partners-actions" role="group" aria-label="Поворот видео">
      <Button type="button" variant="outline" disabled={!ready||disabled} aria-label="Повернуть на 90° против часовой стрелки" onClick={()=>onChange(rotateCrop(value,-1))}>↶ 90°</Button>
      <Button type="button" variant="outline" disabled={!ready||disabled} aria-label="Повернуть на 90° по часовой стрелке" onClick={()=>onChange(rotateCrop(value,1))}>↷ 90°</Button>
      <Button type="button" variant="ghost" disabled={!ready||disabled||!crop.rotation} onClick={()=>onChange(resetRotation(value))}>Сбросить поворот</Button>
      <span role="status">Поворот: {crop.rotation??0}°</span>
    </div>
    <label>Масштаб · {crop.zoom.toFixed(2)}×<input type="range" min="1" max="4" step="0.01" value={crop.zoom} disabled={!ready||disabled}
      onChange={event=>change({...crop,zoom:Number(event.target.value)})}/></label>
    <label>По горизонтали<input type="range" min="0" max="1" step="0.01" value={crop.x} disabled={!ready||disabled||width<=1}
      onChange={event=>change({...crop,x:Number(event.target.value)})}/></label>
    <label>По вертикали<input type="range" min="0" max="1" step="0.01" value={crop.y} disabled={!ready||disabled||height<=1}
      onChange={event=>change({...crop,y:Number(event.target.value)})}/></label>
    <small role="status">{crop.mode!=="auto"?"Выбранная область будет применена при обработке.":"Максимальный квадрат по центру, по возможности со смещением вниз на 5%."}</small>
  </fieldset>;
}
