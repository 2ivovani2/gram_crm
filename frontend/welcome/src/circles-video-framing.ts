export type FrameBounds = {x:number;y:number;width:number;height:number};
export type CircleCrop = {x:number;y:number;zoom:number;rotation?:number;mode?:"auto"|"manual";bounds?:FrameBounds};
export const fullBounds:FrameBounds={x:0,y:0,width:1,height:1};
export const automaticCrop:CircleCrop={x:.5,y:.5,zoom:1,mode:"auto",rotation:0};
export const clamp=(value:number)=>Math.round(Math.max(0,Math.min(1,value))*10000)/10000;

export function validCircleCrop(value:unknown):value is CircleCrop {
  if(!value||typeof value!=="object")return false;
  const c=value as CircleCrop;
  if(Object.keys(c).some(k=>!["x","y","zoom","rotation","mode","bounds"].includes(k))||
    ![c.x,c.y,c.zoom].every(v=>typeof v==="number"&&Number.isFinite(v))||c.x<0||c.x>1||c.y<0||c.y>1||c.zoom<1||c.zoom>4||
    (c.rotation!==undefined&&![0,90,180,270].includes(c.rotation))||(c.mode!==undefined&&!["auto","manual"].includes(c.mode)))return false;
  const b=c.bounds;
  return b===undefined||!!b&&Object.keys(b).length===4&&[b.x,b.y,b.width,b.height].every(v=>typeof v==="number"&&Number.isFinite(v))&&
    b.x>=0&&b.y>=0&&b.width>0&&b.height>0&&b.x+b.width<=1.00001&&b.y+b.height<=1.00001;
}
export function orientedBounds(bounds:FrameBounds,rotation=0):FrameBounds {
  let b=bounds;
  for(let turn=0;turn<rotation/90;turn++)b={x:1-b.y-b.height,y:b.x,width:b.height,height:b.width};
  return b;
}
export function cropGeometry(width:number,height:number,value?:CircleCrop) {
  const c=value??automaticCrop,rotation=c.rotation??0;
  const [w,h]=rotation%180?[height,width]:[width,height];
  const bounds=orientedBounds(c.bounds??fullBounds,rotation);
  const bw=bounds.width*w,bh=bounds.height*h;
  const size=Math.min(bw,bh)/(c.mode==="auto"?1:c.zoom);
  const x=c.mode==="auto"?.5:c.x;
  const y=c.mode==="auto"?(bh>size?clamp(.5+bh*.05/(bh-size)):.5):c.y;
  return {x:bounds.x*w+(bw-size)*x,y:bounds.y*h+(bh-size)*y,size,width:w,height:h,bw,bh,crop:{...c,x,y}};
}
export function rotateCrop(value:CircleCrop|undefined,direction:1|-1):CircleCrop {
  const c=value??automaticCrop;
  return {...c,rotation:((c.rotation??0)+direction*90+360)%360,
    ...(c.mode==="auto"?{}:direction===1?{x:clamp(1-c.y),y:c.x}:{x:c.y,y:clamp(1-c.x)})};
}
export function resetRotation(value?:CircleCrop):CircleCrop {
  let c=value??automaticCrop;
  while(c.rotation)c=rotateCrop(c,-1);
  return c;
}
export function circleUploadPath(crop?:CircleCrop){
  return "/media?kind=circle"+(crop?`&crop=${encodeURIComponent(JSON.stringify(crop))}`:"");
}

export function detectFrameBounds(data:Uint8ClampedArray,w:number,h:number):FrameBounds|undefined {
  const black=(x:number,y:number)=>{const i=(y*w+x)*4;return Math.max(data[i],data[i+1],data[i+2])<16;};
  const row=(y:number)=>{let n=0;for(let x=0;x<w;x++)if(black(x,y))n++;return n/w>.98;};
  const col=(x:number)=>{let n=0;for(let y=0;y<h;y++)if(black(x,y))n++;return n/h>.98;};
  let x=0,y=0,r=w,b=h;
  while(y<b&&row(y))y++;while(b>y&&row(b-1))b--;
  while(x<r&&col(x))x++;while(r>x&&col(r-1))r--;
  if((r-x)*(b-y)<w*h*.2||!(x||y||r<w||b<h))return;
  return {x:x/w,y:y/h,width:(r-x)/w,height:(b-y)/h};
}
