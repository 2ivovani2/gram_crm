import React, { useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CircleRichValue, CircleSpan, CircleEmoji, normalizeCircleSpans } from "./circles-rich-text";
export type { CircleRichValue, CircleSpan, CircleEmoji } from "./circles-rich-text";
import { adminApi } from "./api";
import { EmojiArt } from "./editor/rich-text";
import { Button } from "@santi020k/lumen-react";

type EmojiPack = { title: string; items: { id: string; emoji: string; format: string }[] };
let lastPack: { link: string; pack: EmojiPack } | null = null;

const emojiNames: Record<string, string> = {
  watch: "Смотреть", authors: "Анкета", profile: "Профиль", feed: "Лента", tasks: "Задание",
  shop: "Магазин", next: "Далее", like: "Нравится", dislike: "Не нравится", notice: "Уведомление",
  welcome: "Приветствие", video: "Видео", see: "Смотреть", react: "Реакция", down: "Вниз",
  invite: "Приглашение", male: "Мужская", female: "Женская", close: "Закрыть", info: "Информация",
  purchases: "Покупки", support: "Поддержка", balance: "Баланс", lock: "Доступ", open: "Открыть",
  menu: "Меню", stars: "Stars",
};

export function richForm(form: FormData, ...fields: string[]) {
  return Object.fromEntries(fields.map(field => [field, JSON.parse(String(form.get(field + "_spans") ?? "[]"))]));
}

export function CirclesRichField({ name, label, initial, formatting, catalog, limit, rows = 1, dirty, content, onValueChange, toolbarTarget, disabled = false, invalid = false, errorId, required = true }: {
  name: string; label: string; initial: string; formatting?: CircleSpan[]; catalog?: CircleEmoji[];
  limit: number; rows?: number; dirty: (value: boolean) => void;
  content?: CircleRichValue; onValueChange?: (value: CircleRichValue) => void; toolbarTarget?: HTMLElement | null;
  disabled?: boolean; invalid?: boolean; errorId?: string; required?: boolean;
}) {
  const id = useId();
  const field = useRef<HTMLTextAreaElement>(null);
  const [local, setLocal] = useState<CircleRichValue>({text:initial,spans:formatting ?? []});
  const {text:value,spans} = content ?? local;
  function update(text: string, nextSpans: CircleSpan[]) {
    const next = {text,spans:nextSpans};
    if (!content) setLocal(next);
    onValueChange?.(next);
  }
  const [picker, setPicker] = useState(false);
  const [link, setLink] = useState(lastPack?.link ?? "");
  const [pack, setPack] = useState<EmojiPack | null>(lastPack?.pack ?? null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  async function loadPack() {
    setLoading(true);
    setError("");
    try {
      const next = await adminApi<EmojiPack>(`/editor/emoji-sets?link=${encodeURIComponent(link.trim())}`);
      setPack(next);
      lastPack = { link: link.trim(), pack: next };
    } catch (error) {
      setError(error instanceof Error ? error.message : "Не удалось загрузить набор");
    } finally { setLoading(false); }
  }
  function replace(start: number, end: number, length: number) {
    const delta = length - (end - start);
    return spans.flatMap(span => {
      const finish = span.offset + span.length;
      if (finish <= start) return [span];
      if (span.offset >= end) return [{ ...span, offset: span.offset + delta }];
      return [];
    });
  }
  function changed(next: string) {
    let start = 0;
    while (start < value.length && start < next.length && value[start] === next[start]) start++;
    let oldEnd = value.length, newEnd = next.length;
    while (oldEnd > start && newEnd > start && value[oldEnd - 1] === next[newEnd - 1]) {
      oldEnd--; newEnd--;
    }
    update(next, replace(start, oldEnd, newEnd - start));
  }
  function format(type: "bold" | "italic") {
    if (!field.current) return;
    const { selectionStart: start, selectionEnd: end } = field.current;
    if (start === end || !value.slice(start, end).trim()) { field.current.focus(); return; }
    const same = spans.some(span => span.offset === start && span.length === end - start && span.type === type);
    const next = replace(start, end, end - start);
    update(value, same || next.length >= 64 ? next : [...next, { type, offset: start, length: end - start }]);
    dirty(true);
    field.current.focus();
  }
  function insert(choice: { id: string; fallback: string }) {
    if (!field.current || spans.length >= 64) return;
    const { selectionStart: start, selectionEnd: end } = field.current;
    const fallback = choice.fallback;
    if (value.length - (end - start) + fallback.length > limit) return;
    update(value.slice(0, start) + fallback + value.slice(end), [...replace(start, end, fallback.length),
      { type: "custom_emoji", offset: start, length: fallback.length, custom_emoji_id: choice.id }]);
    dirty(true);
    setPicker(false);
    requestAnimationFrame(() => {
      field.current?.focus();
      field.current?.setSelectionRange(start + fallback.length, start + fallback.length);
    });
  }
  const normalized = normalizeCircleSpans(value, spans);
  let position = 0;
  const preview = normalized.flatMap(span => {
    const plain = value.trim().slice(position, span.offset);
    const node = value.trim().slice(span.offset, span.offset + span.length);
    position = span.offset + span.length;
    return [plain, span.type === "bold" ? <strong key={span.offset}>{node}</strong> :
      span.type === "italic" ? <em key={span.offset}>{node}</em> : <EmojiArt key={span.offset} id={span.custom_emoji_id!} alt={node} scope="admin" />];
  });
  const toolbar = <>
    <div className="circles-rich-toolbar" aria-label={"Оформление — " + label}>
      <Button type="button" variant="outline" disabled={disabled} onClick={() => format("bold")}>Жирный</Button>
      <Button type="button" variant="outline" disabled={disabled} onClick={() => format("italic")}>Курсив</Button>
      <Button type="button" variant="outline" disabled={disabled} aria-expanded={picker} aria-controls={id + "-emoji"}
        onClick={() => setPicker(!picker)}>Премиум-эмодзи</Button>
    </div>
    {picker && <div id={id + "-emoji"} className="circles-emoji-grid" role="group" aria-label="Премиум-эмодзи"
      onKeyDown={event => { if (event.key === "Escape") { event.stopPropagation(); setPicker(false); field.current?.focus(); } }}>
      <label>Ссылка на набор эмодзи
        <input type="url" disabled={disabled} value={link} placeholder="https://t.me/addemoji/NewsEmoji"
          onChange={event => setLink(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); void loadPack(); } }} />
      </label>
      <Button type="button" variant="outline" disabled={disabled || loading || !link.trim()} onClick={() => void loadPack()}>
        {loading ? "Загружаем…" : "Загрузить набор"}
      </Button>
      {error && <p role="alert">{error}</p>}
      {pack && <strong>{pack.title}</strong>}
      <div className="circles-emoji-options">
        {(pack ? pack.items.map(item => ({ id: item.id, fallback: item.emoji, role: item.emoji })) : catalog ?? []).map(item =>
          <Button key={item.id} type="button" variant="outline" disabled={disabled}
            aria-label={pack ? item.fallback : emojiNames[item.role] ?? item.fallback}
            onClick={() => insert(item)}>
            <EmojiArt id={item.id} alt={item.fallback} scope="admin" />
          </Button>)}
      </div>
    </div>}
  </>;
  return <div className="circles-rich-field">
    <label htmlFor={id}>{label}</label>
    <textarea id={id} ref={field} name={name} rows={rows} className="resize-none" required={required} maxLength={limit}
      disabled={disabled} aria-invalid={invalid} aria-describedby={errorId} value={value} onChange={event => changed(rows === 1 ? event.target.value.replace(/\r?\n/g, " ") : event.target.value)} />
    <input type="hidden" name={name + "_spans"} value={JSON.stringify(normalized)} />
    {toolbarTarget ? createPortal(toolbar, toolbarTarget) : toolbar}
    {normalized.length > 0 && <div className="circles-rich-preview" aria-label="Предпросмотр">
      {preview}{value.trim().slice(position)}
    </div>}
  </div>;
}
