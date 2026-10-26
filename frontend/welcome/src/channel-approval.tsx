import React, { useEffect, useRef, useState } from "react";
import { Alert, Button, Input, RadioGroup, Spinner, Switch } from "@santi020k/lumen-react";
import { api, ApiError, requestId } from "./api";
import { delayLabel } from "./editor/types";
import {PageIntro, DetailStrip} from "./miniapp-workspace";

type Channel = {
  id: number; title: string; can_invite_users: boolean; auto_approve: boolean;
  approval_delay_seconds: number; revision: number; pending_requests: number; scheduled_requests: number;
};
type Detail = { channels: Channel[]; channel_approval_enabled: boolean };
function timeText(seconds: number) {
  return [86400, 3600, 60, 1].map(size => {
    const value = Math.floor(seconds / size); seconds %= size;
    return String(value).padStart(2, "0");
  }).join(":");
}
function secondsOf(text: string) {
  if (!/^\d+(?::\d+){0,3}$/.test(text.trim())) throw new Error("Введите время в формате ДД:ЧЧ:ММ:СС, например 00:01:00:00.");
  const n = text.trim().split(":").map(Number).reverse().reduce((sum, value, i) => sum + value * [1,60,3600,86400][i], 0);
  if (!Number.isSafeInteger(n) || n > 15552000) throw new Error("Допустимая задержка — от 0 до 180 дней.");
  return n;
}

export function ChannelApproval({ bot, onBack, onChanged }: {
  bot: { id: number; username: string }; onBack: () => void; onChanged: () => void;
}) {
  const [detail, setDetail] = useState<Detail | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const [sheetVersion, setSheetVersion] = useState(0);
  const [selected, setSelected] = useState<{ channel: Channel; enabled: boolean } | null>(null);
  async function load() {
    setBusy(true); setError("");
    try { const next = await api<Detail>(`/bots/${bot.id}`); setDetail(next); return next; }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  useEffect(() => { void load(); }, [bot.id]);
  async function checkRights(channel: Channel) {
    setBusy(true); setError(""); setNotice("");
    try {
      const result = await api<{ can_invite_users: boolean }>(`/channels/${channel.id}/approval/check-rights`, { method: "POST" });
      setNotice(result.can_invite_users ? "Право принимать заявки подтверждено." : "Нужно право приглашать пользователей. Выдайте его боту в настройках администраторов канала.");
      await load();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <section className="approval-page">
    <Button className="back-link" onClick={onBack}>Назад к ботам</Button>
    <PageIntro eyebrow="ВСТРЕЧАЕМ НОВЫХ УЧАСТНИКОВ" title="Приём заявок" description="Выберите каналы для автоматического приёма. Приветствия работают и при ручном приёме."/><DetailStrip items={[{label:"Бот",value:`@${bot.username}`},{label:"Автоприём",value:`${detail?.channels.filter(c => c.auto_approve).length ?? "…"} из ${detail?.channels.length ?? "…"} каналов`}]}/>
    {busy && <div role="status"><Spinner/> Проверяем настройки…</div>}
    {error && <Alert role="alert" variant="destructive">{error}<Button onClick={() => void load()}>Повторить</Button></Alert>}
    {notice && <p role="status">{notice}</p>}
    {detail && !detail.channel_approval_enabled && <Alert>Настройки по каналам появятся после обновления сервиса. Текущие заявки обрабатываются по прежним настройкам.</Alert>}
    {detail?.channels.length === 0 && <p>У бота пока нет каналов. Подключите канал в owner-боте, затем вернитесь сюда.</p>}
    <div className="approval-list">{detail?.channels.map(channel => <article key={channel.id}>
      <div className="approval-heading"><h3>{channel.title}</h3><label>
        <span className="sr-only">Принимать заявки автоматически: {channel.title}</span>
        <Switch checked={channel.auto_approve} disabled={busy || !detail.channel_approval_enabled || (!channel.can_invite_users && !channel.auto_approve)}
          onChange={e => setSelected({ channel, enabled: e.target.checked })}/>
      </label></div>
      <p>{channel.auto_approve ? "Автоприём включён" : "Ручной приём"} · {channel.pending_requests} ожидают вручную · {channel.scheduled_requests} запланированы</p>
      <Button className="button ghost" disabled={busy || !detail.channel_approval_enabled} onClick={() => setSelected({ channel, enabled: channel.auto_approve })}>
        {channel.approval_delay_seconds ? `Задержка: ${delayLabel(channel.approval_delay_seconds)}` : "Без дополнительной задержки"}
      </Button>
      {!channel.can_invite_users && <div className="approval-rights"><p>Нужно право приглашать пользователей</p><Button disabled={busy} onClick={() => void checkRights(channel)}>Проверить права</Button></div>}
    </article>)}</div>
    {selected && <ApprovalSheet key={`${selected.channel.id}:${selected.channel.revision}:${sheetVersion}`} {...selected}
      onClose={() => setSelected(null)} onSaved={() => { setSelected(null); setNotice("Настройки сохранены. Уже запланированные сроки не изменены."); void load(); onChanged(); }}
      onReload={async () => { const next = await load(); const channel = next?.channels.find(c => c.id === selected.channel.id); if (channel) { setSheetVersion(n => n + 1); setSelected({ channel, enabled: channel.auto_approve }); } }}/>}
  </section>;
}

function ApprovalSheet({ channel, enabled: initial, onClose, onSaved, onReload }: {
  channel: Channel; enabled: boolean; onClose: () => void; onSaved: () => void; onReload: () => Promise<void>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [enabled, setEnabled] = useState(initial), [time, setTime] = useState(timeText(channel.approval_delay_seconds));
  const [includePending, setIncludePending] = useState(false), [busy, setBusy] = useState(false);
  const [error, setError] = useState(""), [conflict, setConflict] = useState(false);
  const [invalidTime, setInvalidTime] = useState(false);
  const timeInput = useRef<HTMLInputElement>(null);
  const retry = useRef<{ body: string; key: string } | null>(null);
  useEffect(() => { const node = dialog.current; node?.showModal(); return () => node?.close(); }, []);
  let delay: number | null = null;
  try { delay = secondsOf(time); } catch { /* Explain validation on Save. */ }
  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setError("");
    let seconds: number;
    try { seconds = secondsOf(time); }
    catch (e) { setError((e as Error).message); setInvalidTime(true); timeInput.current?.focus(); return; }
    setInvalidTime(false); setBusy(true);
    try {
      const body = JSON.stringify({ auto_approve: enabled, approval_delay_seconds: seconds, revision: channel.revision, include_pending: enabled && includePending });
      if (retry.current?.body !== body) retry.current = { body, key: requestId() };
      await api(`/channels/${channel.id}/approval`, { method: "PATCH", body, headers: { "Idempotency-Key": retry.current.key } });
      onSaved();
    } catch (e) { setError((e as Error).message); setConflict(e instanceof ApiError && e.status === 409); }
    finally { setBusy(false); }
  }
  return <dialog className="approval-sheet" ref={dialog} aria-labelledby="approval-title" onCancel={e => { e.preventDefault(); if (!busy) onClose(); }}>
    <form noValidate onSubmit={save}>
      <div className="approval-heading"><h3 id="approval-title">{channel.title}</h3><Button type="button" disabled={busy} onClick={onClose}>Закрыть</Button></div>
      <label className="approval-switch"><span>Принимать заявки автоматически</span><Switch checked={enabled} disabled={busy || (!channel.can_invite_users && !enabled)} onChange={e => setEnabled(e.target.checked)}/></label>
      {!channel.can_invite_users && <Alert>Нужно право приглашать пользователей. Включить автоприём можно после проверки прав.</Alert>}
      <label className="approval-time">Задержка · ДД:ЧЧ:ММ:СС<Input ref={timeInput} value={time} disabled={busy} onChange={e => {setTime(e.target.value);if(invalidTime)setError("");setInvalidTime(false)}} inputMode="text" autoComplete="off" aria-invalid={invalidTime} aria-describedby={`approval-delay-help${invalidTime ? " approval-delay-error" : ""}`}/></label>
      <div className="approval-presets">{[[0,"Без дополнительной задержки"],[30,"30 секунд"],[60,"1 минута"],[300,"5 минут"]].map(([n,label]) => <Button key={n} type="button" disabled={busy} aria-pressed={delay === n} onClick={() => setTime(timeText(Number(n)))}>{label}</Button>)}</div>
      <p id="approval-delay-help" className="muted">Задержка отсчитывается от подачи заявки. Короткое приветствие завершим перед принятием.</p>
      <p aria-live="polite">{!enabled ? "Автоприём выключен. Введённое время сохранится." : delay === null ? "Укажите корректное время." : delay ? `Принятие не раньше чем через ${delayLabel(delay)}.` : "Принятие после короткого приветствия, без дополнительной задержки."}</p>
      {enabled && !channel.auto_approve && channel.pending_requests > 0 && <RadioGroup disabled={busy} className="approval-backlog">
        <legend>{channel.pending_requests} накопленных заявок. Какие принимать?</legend>
        <label><input type="radio" name="backlog" checked={!includePending} onChange={() => setIncludePending(false)}/>Только новые</label>
        <label><input type="radio" name="backlog" checked={includePending} onChange={() => setIncludePending(true)}/>Новые и накопленные</label>
      </RadioGroup>}
      {!enabled && channel.scheduled_requests > 0 && <p>Остановим ещё не отправленные операции принятия: {channel.scheduled_requests}. Приветствия продолжатся; уже выполняющийся запрос Telegram отменить нельзя.</p>}
      {error && <Alert id={invalidTime ? "approval-delay-error" : undefined} role="alert" variant="destructive">{error}{conflict && <Button type="button" disabled={busy} onClick={() => void onReload()}>Загрузить актуальные настройки</Button>}</Alert>}
      <div className="approval-actions"><span role="status">{busy ? "Сохраняем…" : enabled === channel.auto_approve && delay === channel.approval_delay_seconds && !includePending ? "Настройки сохранены" : "Изменения ещё не сохранены"}</span><Button type="submit" className="button acid" disabled={busy || conflict}>{busy ? "Сохраняем…" : "Сохранить"}</Button></div>
    </form>
  </dialog>;
}
