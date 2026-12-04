import type { CircleRichValue, CircleSpan } from "./circles-rich-text";
import { normalizeCircleSpans } from "./circles-rich-text";
import {CircleCrop,validCircleCrop} from "./circles-video-crop";

export type BulkAuthor = { id: number; name: string; published?: boolean };
export type BulkState = "draft" | "published" | "archived";
export type BulkValues = {
  title: CircleRichValue; author?: BulkAuthor; usd: string; stars: string; rub: string;
  order: string; state: BulkState;
};
export type BulkField = "title" | "formatting" | "author" | "usd" | "stars" | "rub" | "order" | "state";
export type BulkErrors = Partial<Record<BulkField | "file", string>>;
export type ClipPayload = {
  title: string; rich_text: { title: CircleSpan[] }; author_id: number; media_id: string;
  price_cents: number; stars_price: number; rub_price_cents: number; sort_order: number; status: BulkState;
};
export type BulkRow = BulkValues & {
  file: File; uploadKey: string; saveKey: string; selected: boolean; started?: boolean;
  status: "queued" | "uploading" | "saving" | "success" | "error" | "interrupted" | "excluded";
  mediaId?: string; clipId?: number | string; attempt?: ClipPayload; saveUncertain?: boolean; rejectedFile?: boolean; excluded?: boolean; error?: string;
  errors?: BulkErrors; formattingError?: string;
  crop?:CircleCrop; cancelPending?:boolean;
};
export type BulkDraft = {
  version: 1; common: BulkValues; fields: BulkField[]; scope: "all" | "selected"; rows: BulkRow[];
};
export const BULK_PAGE_SIZE = 20;
export const BULK_FIELD_LABELS: Record<BulkField, string> = {
  author: "Автор", title: "Название", formatting: "Оформление", usd: "Цена Crypto Pay",
  stars: "Цена Stars", rub: "Цена в рублях", order: "Порядок", state: "Состояние",
};
export function emptyBulkDraft(author?: BulkAuthor): BulkDraft {
  return { version: 1, common: { title: {text:"",spans:[]}, author, usd:"", stars:"", rub:"", order:"0", state:"draft" },
    fields: [], scope: "all", rows: [] };
}
export function editableBulkRow(row: BulkRow) {
  return !row.cancelPending && !row.clipId && !row.excluded && !row.attempt && !["uploading", "saving", "success"].includes(row.status);
}
export function priceCents(value: string): number | undefined {
  const text = value.trim().replace(",", ".");
  if (!/^\d+(\.\d{1,2})?$/.test(text)) return;
  const [whole, fraction = ""] = text.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  if (cents > 0 && cents <= 100_000_000n) return Number(cents);
}
function integer(value: string, minimum: number, maximum: number) {
  if (!/^\d+$/.test(value)) return;
  const number = Number(value);
  return Number.isSafeInteger(number) && number >= minimum && number <= maximum ? number : undefined;
}
function validFormatting(value: CircleRichValue) {
  const boundaries = new Set([0]);
  let length = 0;
  for (const char of value.text) { length += char.length; boundaries.add(length); }
  if (value.spans.length > 64) return false;
  let previous = 0;
  for (const span of [...value.spans].sort((a,b) => a.offset-b.offset)) {
    const end = span.offset + span.length;
    if (!Number.isInteger(span.offset) || !Number.isInteger(span.length) || span.length <= 0 ||
        span.offset < previous || !boundaries.has(span.offset) || !boundaries.has(end) ||
        !["bold","italic","custom_emoji"].includes(span.type) ||
        (span.type === "custom_emoji" ? !/^\d{1,20}$/.test(span.custom_emoji_id ?? "") : span.custom_emoji_id !== undefined)) return false;
    previous = end;
  }
  return true;
}
export function validateBulkRow(row: BulkRow): BulkErrors {
  const errors: BulkErrors = {};
  if (!(row.file instanceof File) || !row.file.name.trim() || row.file.size <= 0 || row.file.size > 40 * 1024 * 1024)
    errors.file = "Выберите непустое видео размером до 40 МБ.";
  if(row.crop!==undefined&&!validCircleCrop(row.crop))errors.file="Выберите область видео заново.";
  if (!row.title.text.trim() || row.title.text.trim().length > 128) errors.title = "Укажите название: от 1 до 128 символов.";
  if (row.formattingError || !validFormatting(row.title)) errors.formatting = row.formattingError || "Проверьте выделение и оформление названия.";
  if (!row.author || !Number.isSafeInteger(row.author.id) || row.author.id <= 0) errors.author = "Выберите автора.";
  else if (row.state === "published" && row.author.published === false) errors.author = "Сначала опубликуйте анкету автора.";
  if (priceCents(row.usd) === undefined) errors.usd = "Укажите цену USD больше 0, не более 1 000 000, до двух знаков после запятой.";
  if (priceCents(row.rub) === undefined) errors.rub = "Укажите цену ₽ больше 0, не более 1 000 000, до двух знаков после запятой.";
  if (integer(row.stars,1,1_000_000) === undefined) errors.stars = "Укажите целую цену Stars от 1 до 1 000 000.";
  if (integer(row.order,0,1_000_000) === undefined) errors.order = "Укажите целый порядок от 0 до 1 000 000.";
  if (!["draft","published","archived"].includes(row.state)) errors.state = "Выберите состояние кружка.";
  return errors;
}
export function clipPayload(row: BulkRow): ClipPayload {
  if (Object.keys(validateBulkRow(row)).length || !row.mediaId) throw new Error("Проверьте поля строки перед сохранением.");
  return { title:row.title.text.trim(), rich_text:{title:normalizeCircleSpans(row.title.text,row.title.spans)},
    author_id:row.author!.id, media_id:row.mediaId, price_cents:priceCents(row.usd)!,
    stars_price:Number(row.stars), rub_price_cents:priceCents(row.rub)!, sort_order:Number(row.order), status:row.state };
}
export function addBulkRows(draft: BulkDraft, files: File[], key: () => string): BulkDraft {
  const start = integer(draft.common.order,0,1_000_000) ?? 0;
  let order = draft.rows.length ? draft.rows.reduce((maximum,row) => Math.max(maximum,integer(row.order,0,1_000_000) ?? start),start) + 1 : start;
  const rows: BulkRow[] = files.map(file => ({ file, title:{text:file.name.replace(/\.[^.]+$/, ""),spans:[]},
    author:draft.common.author, usd:"",stars:"",rub:"",order:String(order++),state:"draft",selected:true,
    uploadKey:key(),saveKey:key(),status:"queued" }));
  return { ...draft, rows:[...draft.rows,...rows] };
}
export function bulkTargets(draft: BulkDraft) {
  return draft.rows.filter(row => editableBulkRow(row) && (draft.scope === "all" || row.selected));
}
export function applyBulkValues(draft: BulkDraft): BulkDraft {
  let order = integer(draft.common.order,0,1_000_000);
  return {...draft, rows:draft.rows.map(row => {
    if (!editableBulkRow(row) || (draft.scope === "selected" && !row.selected)) return row;
    let next: BulkRow = {...row, errors:{}, error:undefined};
    for (const field of draft.fields) {
      if (field === "title") {
        if (next.title.spans.some(span => span.type === "custom_emoji" &&
          next.title.text.slice(span.offset,span.offset+span.length) !== draft.common.title.text.slice(span.offset,span.offset+span.length)))
          next.formattingError = "Оформление эмодзи не подходит к новому названию. Исправьте оформление строки.";
        next = {...next,title:{...next.title,text:draft.common.title.text}};
      }
      else if (field !== "formatting" && field !== "order") next = {...next,[field]:draft.common[field]};
    }
    if (draft.fields.includes("order")) next.order = order !== undefined ? String(order++) : draft.common.order;
    if (draft.fields.includes("formatting")) {
      const sourceText = draft.common.title.text.trim(), targetText = next.title.text.trim();
      const leading = next.title.text.length-next.title.text.trimStart().length;
      const normalized = normalizeCircleSpans(draft.common.title.text,draft.common.title.spans);
      const mismatch = normalized.some(span => span.type === "custom_emoji" &&
        sourceText.slice(span.offset,span.offset+span.length) !== targetText.slice(span.offset,span.offset+span.length));
      const spans = normalized.map(span => ({...span,offset:leading+span.offset,
        length:span.type !== "custom_emoji" && span.offset===0 && span.length===sourceText.length ? targetText.length : span.length}));
      if (mismatch || !validFormatting({text:next.title.text,spans})) {
        next.formattingError = "Оформление не подходит к этому названию. Выберите также «Название» или исправьте строку.";
      } else { next.title={...next.title,spans}; next.formattingError=undefined; }
    }
    return next;
  })};
}
export function resumeBulkDraft(draft: BulkDraft) {
  return {...draft,rows:draft.rows.map(row => ["uploading","saving"].includes(row.status) ?
    {...row,status:"interrupted" as const,saveUncertain:row.saveUncertain||!!row.attempt,error:row.attempt ? "Ответ о сохранении не получен. Повторите запрос с прежними параметрами." : "Загрузка прервана. Повторите незавершённую строку."} : row)};
}

export function validateBulkCommon(draft: BulkDraft): BulkErrors {
  const sample: BulkRow = {...draft.common,file:new File(["x"],"sample.mp4"),uploadKey:"",saveKey:"",selected:true,status:"queued"};
  const errors=validateBulkRow(sample), chosen:BulkErrors={};
  for(const field of draft.fields) if(errors[field]) chosen[field]=errors[field];
  if(draft.fields.includes("order") && integer(draft.common.order,0,1_000_000)!==undefined &&
    Number(draft.common.order)+bulkTargets(draft).length-1>1_000_000) chosen.order="Последний порядок не должен превышать 1 000 000.";
  return chosen;
}
export function checkedBulkDraft(value: unknown): BulkDraft {
  const fail=()=>{throw new Error("Сохранённый пакет повреждён. Не загружайте его заново; обратитесь в поддержку.");};
  const object=(v:unknown):v is Record<string,unknown> => !!v && typeof v==="object";
  const rich=(v:unknown)=>object(v)&&typeof v.text==="string"&&Array.isArray(v.spans)&&v.spans.every(s=>object(s)&&typeof s.type==="string"&&typeof s.offset==="number"&&typeof s.length==="number");
  const values=(v:unknown)=>object(v)&&rich(v.title)&&["usd","stars","rub","order","state"].every(k=>typeof v[k]==="string")&&
    (v.author===undefined||(object(v.author)&&typeof v.author.id==="number"&&typeof v.author.name==="string"));
  if(!object(value)||value.version!==1||!values(value.common)||!Array.isArray(value.fields)||
    !value.fields.every(f=>typeof f==="string"&&f in BULK_FIELD_LABELS)||!["all","selected"].includes(String(value.scope))||!Array.isArray(value.rows)) return fail();
  const keys=new Set<string>();
  for(const row of value.rows) {
    if(!object(row)||!values(row)||!(row.file instanceof File)||typeof row.uploadKey!=="string"||!row.uploadKey||typeof row.saveKey!=="string"||!row.saveKey||
      keys.has(row.uploadKey)||keys.has(String(row.saveKey))||row.uploadKey===row.saveKey||typeof row.selected!=="boolean"||!["queued","uploading","saving","success","error","interrupted","excluded"].includes(String(row.status))||
      (row.crop!==undefined&&!validCircleCrop(row.crop))||
      (row.mediaId!==undefined&&typeof row.mediaId!=="string")||(row.clipId!==undefined&&typeof row.clipId!=="string"&&typeof row.clipId!=="number")||
      (row.attempt!==undefined&&(!object(row.attempt)||typeof row.attempt.media_id!=="string"||typeof row.attempt.title!=="string"))) return fail();
    keys.add(row.uploadKey);keys.add(row.saveKey);
    if(row.status==="success"&&!row.clipId)return fail();
    if(row.cancelPending!==undefined&&typeof row.cancelPending!=="boolean")return fail();
    if(row.excluded && (!row.rejectedFile || row.mediaId || row.attempt || row.clipId || row.status!=="excluded"))return fail();
    if(row.attempt){
      let expected:ClipPayload;
      try{expected=clipPayload(row as unknown as BulkRow);}catch{return fail();}
      for(const key of Object.keys(expected) as (keyof ClipPayload)[])
        if(JSON.stringify(expected[key])!==JSON.stringify(row.attempt[key]))return fail();
    }
  }
  return value as unknown as BulkDraft;
}
