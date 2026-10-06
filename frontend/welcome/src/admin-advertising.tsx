import React, { useEffect, useRef, useState } from "react";
import { adminApi, ApiError } from "./api";
import { ChainComposer, ChainPreview, validateChain } from "./editor/composer";
import { ExitDialog } from "./editor/exit-dialog";
import type { LeaveGuard } from "./editor/exit-dialog";
import { blankStep, hasPremium } from "./editor/types";
import type { Chain, Step } from "./editor/types";
import "./catalog.css";

type Draft = { id?: number; name: string; revision: number; spec: Step };
type Stats = { sent: number; scheduled: number; processing: number; retry: number; failed: number; cancelled: number;
  clicks: number; clicked_deliveries: number; ctr: number; last_sent_at: string | null;
  buttons: { text: string; url: string; clicks: number }[] };
type Creative = Draft & { id: number; stats: Stats };
type State = { enabled: boolean; creative_id: number | null; revision: number };
type Data = { state: State; creatives: Creative[] };
const fresh = (): Draft => ({ name: "", revision: 0, spec: blankStep() });
const draftOf = ({ id, name, revision, spec }: Draft): Draft => ({ id, name, revision, spec: structuredClone(spec) });
const chainOf = (draft: Draft): Chain => ({ first_delay_seconds: 0, steps: [draft.spec] });
const clean = (step: Step) => {
  const { id, localId, editor_read_only, ...rest } = step;
  return { ...rest, delay_after_seconds: 0, attachments: rest.attachments.map(({ id, media_id, preview_url, ...media }) => media) };
};
const number = (value: number) => value.toLocaleString("ru-RU");

export default function AdminAdvertising({ onLeaveGuard }: { onLeaveGuard: (guard: LeaveGuard | null) => void }) {
  const [data, setData] = useState<Data | null>(null), [days, setDays] = useState(30),
    [loading, setLoading] = useState(false), [busy, setBusy] = useState(false), [uploading, setUploading] = useState(false),
    [loadError, setLoadError] = useState(""), [error, setError] = useState(""), [notice, setNotice] = useState(""),
    [draft, setDraft] = useState<Draft>(fresh), [conflict, setConflict] = useState(false), [exit, setExit] = useState(false);
  const baseline = useRef(JSON.stringify(draft)), version = useRef(0), leave = useRef<() => void>(() => {});
  const dirty = JSON.stringify(draft) !== baseline.current;
  const load = async () => {
    const current = ++version.current;
    setLoading(true); setLoadError("");
    try {
      const next = await adminApi<Data>(`/advertising?days=${days}`);
      if (current === version.current) setData(next);
      return next;
    } catch (e) { if (current === version.current) setLoadError((e as Error).message); }
    finally { if (current === version.current) setLoading(false); }
  };
  useEffect(() => { void load(); return () => { version.current++; }; }, [days]);
  const replace = (next: Draft) => { const value = draftOf(next); baseline.current = JSON.stringify(value); setDraft(value);
    setError(""); setNotice(""); setConflict(false); };
  const requestLeave: LeaveGuard = next => {
    if (busy || uploading) return;
    if (dirty) { leave.current = next; setExit(true); } else next();
  };
  useEffect(() => { onLeaveGuard(requestLeave); return () => onLeaveGuard(null); }, [dirty, busy, uploading, onLeaveGuard]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  const save = async (): Promise<boolean> => {
    const problem = !draft.name.trim() ? "Укажите название сообщения." : validateChain(chainOf(draft), 1, 1);
    if (problem) { setError(problem); if (!draft.name.trim()) document.getElementById("advertising-name")?.focus(); return false; }
    setBusy(true); setError(""); setNotice("");
    try {
      const saved = await adminApi<Draft>(draft.id ? `/advertising/${draft.id}` : "/advertising", {
        method: draft.id ? "PUT" : "POST", body: JSON.stringify({ name: draft.name.trim(), spec: clean(draft.spec), expected_revision: draft.revision }),
      });
      replace(saved); setNotice("Сохранено. Уже поставленные в очередь сообщения не изменены.");
      await load(); return true;
    } catch (e) { setError((e as Error).message); setConflict(e instanceof ApiError && e.status === 409); return false; }
    finally { setBusy(false); }
  };
  const configure = async (patch: Partial<State>) => {
    if (!data) return;
    setBusy(true); setError(""); setNotice("");
    const previous = data.state;
    setData(current => current ? { ...current, state: { ...current.state, ...patch } } : current);
    try {
      const state = await adminApi<State>("/advertising/state", { method: "POST", body: JSON.stringify({
        enabled: data.state.enabled, creative_id: data.state.creative_id, expected_revision: data.state.revision, ...patch,
      }) });
      setData(current => current ? { ...current, state } : current);
      setNotice("Настройки сохранены. Изменения действуют только для новых приветствий.");
    } catch (e) {
      setData(current => current ? { ...current, state: previous } : current);
      setError((e as Error).message); if (e instanceof ApiError && e.status === 409) await load();
    }
    finally { setBusy(false); }
  };
  return <section className="template-workspace advertising-workspace" aria-label="Общая реклама">
    <p className="composer-notice">Одно выбранное сообщение отправляется последним после успешного приветствия через клиентские боты — для Free и Business. В клиентском предпросмотре оно скрыто. Выключение и изменения не затрагивают очередь.</p>
    {loadError && <div role="alert"><p>{loadError}</p><button className="button ghost" onClick={() => void load()}>Повторить загрузку</button></div>}
    {error && <p className="composer-error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {loading && <p role="status">Загружаем рекламу и статистику…</p>}
    {data && <>
      <div className="composer-actions">
        <label><input type="checkbox" checked={data.state.enabled} disabled={busy || loading || !data.state.creative_id}
          onChange={e => void configure({ enabled: e.target.checked })}/> Общая отправка: {data.state.enabled ? "включена" : "выключена"}</label>
        <label>Период статистики <select value={days} disabled={busy} onChange={e => setDays(Number(e.target.value))}>
          <option value={7}>7 дней</option><option value={30}>30 дней</option><option value={0}>Всё время</option></select></label>
        <button className="button ghost" disabled={busy || uploading} onClick={() => requestLeave(() => replace(fresh()))}>Новое сообщение</button>
      </div>
      {!data.state.creative_id && <p>Выберите сохранённое сообщение, чтобы включить отправку.</p>}
      <div className="records" role="radiogroup" aria-label="Выбранное рекламное сообщение">
        {!data.creatives.length && <p>Сообщений пока нет. Создайте первое в редакторе ниже.</p>}
        {data.creatives.map(item => <article key={item.id}>
          <header><label><input type="radio" name="advertising-selection" checked={data.state.creative_id === item.id}
            disabled={busy || loading} onChange={() => void configure({ creative_id: item.id })}/><strong>{item.name}</strong></label>
            <button className="button ghost" disabled={busy || uploading} onClick={() => requestLeave(() => replace(item))}>Редактировать {item.name}</button></header>
          <p>{data.state.creative_id === item.id ? "Выбрано" : "Не выбрано"} · Редакция {item.revision}</p>
          <p>Отправлено: {number(item.stats.sent)} · Ожидает: {number(item.stats.scheduled + item.stats.processing)} · Повторы: {number(item.stats.retry)} · Ошибки: {number(item.stats.failed)} · Отменено: {number(item.stats.cancelled)}</p>
          <p>Переходы: {number(item.stats.clicks)} · Отправки с переходом: {number(item.stats.clicked_deliveries)} · CTR: {(item.stats.ctr * 100).toFixed(1)}%</p>
          <p>Последняя отправка: {item.stats.last_sent_at ? new Date(item.stats.last_sent_at).toLocaleString("ru-RU") : "ещё не было"}</p>
          {!!item.stats.buttons.length && <details><summary>Переходы по кнопкам</summary>{item.stats.buttons.map((button, i) => <p key={i}>{button.text} · {button.url} · {number(button.clicks)}</p>)}</details>}
        </article>)}
      </div>
      <form noValidate onSubmit={e => { e.preventDefault(); void save(); }}>
        <h2>{draft.id ? "Редактировать сообщение" : "Новое сообщение"}</h2>
        <fieldset disabled={busy || uploading}>
          <label htmlFor="advertising-name">Внутреннее название</label>
          <input id="advertising-name" maxLength={128} value={draft.name} aria-invalid={!!error && !draft.name.trim()}
            onChange={e => { setDraft(current => ({ ...current, name: e.target.value })); setNotice(""); }}/>
        </fieldset>
        <div className="composer-layout"><fieldset disabled={busy}>
          <ChainComposer key={`${draft.id ?? draft.spec.localId ?? "new"}:${draft.revision}`} value={chainOf(draft)} scope="admin" variant="advertising" maxSteps={1} maxFiles={1} allowSubscribe={false}
            problem={error} onBusyChange={setUploading} onChange={chain => { setDraft(current => ({ ...current, spec: chain.steps[0] })); setNotice(""); }}/>
        </fieldset><div><h3>Предпросмотр для администратора</h3><ChainPreview chain={chainOf(draft)} scope="admin"/></div></div>
        {hasPremium(chainOf(draft)) && <p className="composer-notice">Премиум-эмодзи сохраняются. Их отображение зависит от возможностей клиентского бота в Telegram.</p>}
        {conflict && <button type="button" className="button ghost" disabled={busy || uploading} onClick={() => requestLeave(() => {
          void load().then(next => { const server = next?.creatives.find(item => item.id === draft.id); if (server) replace(server); });
        })}>Загрузить серверную версию</button>}
        <footer className="editor-footer"><span role="status">{busy ? "Сохраняем…" : uploading ? "Загружаем файл…" : conflict ? "Конфликт редакций" : dirty ? "Есть несохранённые изменения" : "Изменения сохранены"}</span>
          <button className="button acid" disabled={busy || uploading || (draft.id !== undefined && !dirty)}>Сохранить сообщение</button></footer>
      </form>
    </>}
    {exit && <ExitDialog title="Сохранить изменения рекламного сообщения?" busy={busy || uploading}
      onSave={() => void save().then(ok => { if (ok) { setExit(false); leave.current(); } })}
      onDiscard={() => { setExit(false); leave.current(); }} onCancel={() => setExit(false)}/>}
  </section>;
}
