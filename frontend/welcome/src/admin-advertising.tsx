import {AdminSectionPanel,AdminMetricCard,AdminStatus} from "./admin-ui";
import React, { useEffect, useRef, useState } from "react";
import { adminApi, ApiError } from "./api";
import { ChainComposer, ChainPreview, validateChain } from "./editor/composer";
import { ExitDialog } from "./editor/exit-dialog";
import type { LeaveGuard } from "./editor/exit-dialog";
import { blankStep, hasPremium } from "./editor/types";
import type { Chain, Step } from "./editor/types";
import "./admin-advertising.css";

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
  return { ...rest, attachments: rest.attachments.map(({ id, media_id, preview_url, ...media }) => media) };
};
const number = (value: number) => value.toLocaleString("ru-RU");

export default function AdminAdvertising({ onLeaveGuard }: { onLeaveGuard: (guard: LeaveGuard | null) => void }) {
  const [data, setData] = useState<Data | null>(null), [days, setDays] = useState(30),
    [loading, setLoading] = useState(false), [busy, setBusy] = useState(false), [uploading, setUploading] = useState(false),
    [loadError, setLoadError] = useState(""), [error, setError] = useState(""), [notice, setNotice] = useState(""),
    [draft, setDraft] = useState<Draft>(fresh), [conflict, setConflict] = useState(false), [exit, setExit] = useState(false), [editing, setEditing] = useState(false);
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
  const open = (item: Draft) => { replace(item); setEditing(true);
    requestAnimationFrame(() => document.getElementById("advertising-name")?.focus()); };
  const close = () => { replace(fresh()); setEditing(false);
    requestAnimationFrame(() => document.getElementById("advertising-library")?.focus()); };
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
    const problem = !draft.name.trim() ? "Укажите название сообщения." : validateChain(chainOf(draft), 1, 3);
    if (problem) { setError(problem); if (!draft.name.trim()) document.getElementById("advertising-name")?.focus(); return false; }
    setBusy(true); setError(""); setNotice("");
    try {
      const saved = await adminApi<Draft>(draft.id ? `/advertising/${draft.id}` : "/advertising", {
        method: draft.id ? "PUT" : "POST", body: JSON.stringify({ name: draft.name.trim(), spec: clean(draft.spec), expected_revision: draft.revision }),
      });
      replace(saved); setNotice("Сохранено. Уже поставленные в очередь сообщения не изменены.");
      await load(); setEditing(false);
      requestAnimationFrame(() => document.getElementById("advertising-library")?.focus()); return true;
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
    {loadError && <div role="alert"><p>{loadError}</p><button className="button ghost" onClick={() => void load()}>Повторить загрузку</button></div>}
    {error && <p id="advertising-error" className="composer-error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {loading && <p role="status">Загружаем рекламу и статистику…</p>}
    {data && <>
      <div className="ad-control">
        <div><span className={`ad-state ${data.state.enabled ? "is-on" : ""}`}>{data.state.enabled ? "Отправка включена" : "Отправка выключена"}</span>
          <h2>Последнее сообщение в приветствии</h2>
          <p>Для всех ботов на Free и Business. Уже поставленные в очередь сообщения сохраняются.</p>
          <small>{data.state.creative_id ? `Выбрано: ${data.creatives.find(item => item.id === data.state.creative_id)?.name ?? "сообщение"}` : "Сначала создайте и выберите сообщение."}</small>
        </div>
        <button type="button" className="ad-switch" role="switch" aria-label="Отправлять рекламу после приветствий" aria-checked={data.state.enabled}
          disabled={busy || loading || !data.state.creative_id} onClick={() => void configure({ enabled: !data.state.enabled })}>
          <span className="ad-switch-track" aria-hidden="true"><i/></span><span>{data.state.enabled ? "Вкл" : "Выкл"}</span>
        </button>
      </div>
      {!editing && <>
        <header className="ad-library-head">
          <div><h2 id="advertising-library" tabIndex={-1}>Сообщения <small>{data.creatives.length}</small></h2><p>Выбрано может быть только одно.</p></div>
          <button className="button acid" disabled={busy || uploading} onClick={() => requestLeave(() => open(fresh()))}>Новое сообщение</button>
        </header>
        <label className="ad-period">Статистика за <select aria-label="Период статистики" value={days} disabled={busy} onChange={e => setDays(Number(e.target.value))}>
          <option value={7}>7 дней</option><option value={30}>30 дней</option><option value={0}>Всё время</option></select></label>
        <div className="ad-library" role="radiogroup" aria-label="Выбранное рекламное сообщение">
          {!data.creatives.length && <div className="ad-empty"><h3>Сообщений пока нет.</h3><p>Создайте сообщение с текстом, медиа и кнопками. Затем выберите его и включите отправку.</p></div>}
          {data.creatives.map(item => <AdminSectionPanel className="ad-record" key={item.id}>
            <header><label className="ad-choice"><input type="radio" name="advertising-selection" checked={data.state.creative_id === item.id}
              disabled={busy || loading} onChange={() => void configure({ creative_id: item.id })}/><strong>{item.name}</strong></label>
              <AdminStatus tone={data.state.creative_id===item.id?"success":"neutral"}>{data.state.creative_id === item.id ? "Выбрано" : "Не выбрано"} · v{item.revision}</AdminStatus>
              <button className="button ghost ad-edit" aria-label={`Редактировать ${item.name}`} disabled={busy || uploading} onClick={() => requestLeave(() => open(item))}>Редактировать</button></header>
            <div className="ad-metrics"><AdminMetricCard label="Отправлено" value={number(item.stats.sent)}/><AdminMetricCard label="Переходы" value={number(item.stats.clicks)}/><AdminMetricCard label="CTR" value={`${(item.stats.ctr * 100).toFixed(1)}%`}/><AdminMetricCard label="Ожидает" value={number(item.stats.scheduled+item.stats.processing)}/></div>
            <p className="ad-delivery">Повторы: {number(item.stats.retry)} · Ошибки: {number(item.stats.failed)} · Отменено: {number(item.stats.cancelled)} · Отправки с переходом: {number(item.stats.clicked_deliveries)}</p>
            <p className="ad-last">Последняя отправка: {item.stats.last_sent_at ? new Date(item.stats.last_sent_at).toLocaleString("ru-RU") : "ещё не было"}</p>
            {!!item.stats.buttons.length && <details><summary>Переходы по кнопкам</summary>{item.stats.buttons.map((button, i) => <p key={i}>{button.text} · {button.url} · {number(button.clicks)}</p>)}</details>}
          </AdminSectionPanel>)}
        </div>
      </>}
      {editing && <form noValidate onSubmit={e => { e.preventDefault(); void save(); }}>
        <header className="ad-editor-head"><h2>{draft.id ? "Редактировать сообщение" : "Новое сообщение"}</h2>
          <button type="button" className="button ghost" disabled={busy || uploading} onClick={() => requestLeave(close)}>К сообщениям</button></header>
        <fieldset className="workspace-fields ad-name" disabled={busy || uploading}>
          <label htmlFor="advertising-name">Внутреннее название</label>
          <input id="advertising-name" maxLength={128} value={draft.name} aria-invalid={!!error && !draft.name.trim()} aria-describedby={error ? "advertising-error" : undefined}
            onChange={e => { setDraft(current => ({ ...current, name: e.target.value })); setNotice(""); }}/>
        </fieldset>
        <div className="composer-layout"><fieldset className="workspace-fields" disabled={busy}>
          <ChainComposer key={`${draft.id ?? draft.spec.localId ?? "new"}:${draft.revision}`} value={chainOf(draft)} scope="admin" variant="advertising" maxSteps={1} maxFiles={3} allowSubscribe={false}
            problem={error} onBusyChange={setUploading} onChange={chain => { setDraft(current => ({ ...current, spec: chain.steps[0] })); setNotice(""); }}/>
        </fieldset><div className="ad-preview"><h3>В Telegram</h3><ChainPreview chain={chainOf(draft)} scope="admin" variant="advertising"/></div></div>
        {hasPremium(chainOf(draft)) && <p className="composer-notice">Премиум-эмодзи сохраняются. Их отображение зависит от возможностей клиентского бота в Telegram.</p>}
        {conflict && <button type="button" className="button ghost" disabled={busy || uploading} onClick={() => requestLeave(() => {
          void load().then(next => { const server = next?.creatives.find(item => item.id === draft.id); if (server) replace(server); });
        })}>Загрузить серверную версию</button>}
        <footer className="editor-footer"><span role="status">{busy ? "Сохраняем…" : uploading ? "Загружаем файл…" : conflict ? "Конфликт редакций" : dirty ? "Есть несохранённые изменения" : "Изменения сохранены"}</span>
          <button className="button acid" disabled={busy || uploading || (draft.id !== undefined && !dirty)}>Сохранить сообщение</button></footer>
      </form>}
    </>}
    {exit && <ExitDialog title="Сохранить изменения рекламного сообщения?" busy={busy || uploading}
      onSave={() => void save().then(ok => { if (ok) { setExit(false); leave.current(); } })}
      onDiscard={() => { setExit(false); leave.current(); }} onCancel={() => setExit(false)}/>}
  </section>;
}
