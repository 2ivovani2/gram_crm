import React, { useEffect, useId, useRef, useState } from "react";
import { Alert, Button, Input, Spinner, Switch, Textarea } from "@santi020k/lumen-react";
import { api, ApiError, requestId } from "./api";
import { ExitDialog, type LeaveGuard } from "./editor/exit-dialog";

type Setting = { audience_captcha_enabled: boolean; audience_captcha_text?: string;
  audience_captcha_button_text?: string; audience_captcha_revision?: number };
type Change = { enabled: boolean; text?: string; button_text?: string; revision?: number };
const defaultText = "Подтвердите, что вы человек.", defaultButton = "✅ Я человек";

export function BotAudienceSettings({ bot, onSaved, onGuardChange }: {
  bot: { id: number; username: string; audience_captcha_enabled?: boolean };
  onSaved: (enabled: boolean) => void; onGuardChange?: (guard: LeaveGuard | null) => void;
}) {
  const helpId = useId(), messageId = useId(), buttonId = useId(), errorId = useId();
  const [server, setServer] = useState<Setting | null>(null);
  const [text, setText] = useState(defaultText), [button, setButton] = useState(defaultButton);
  const [busy, setBusy] = useState(false), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false), [conflict, setConflict] = useState(false);
  const [pendingLeave, setPendingLeave] = useState<(() => void) | null>(null);
  const [reloadConfirm, setReloadConfirm] = useState(false);
  const inFlight = useRef(false), controller = useRef<AbortController | null>(null);
  const retry = useRef<{ body: Change; key: string } | null>(null);
  const failed = useRef<Change | null>(null), input = useRef<HTMLTextAreaElement>(null);
  const dirty = Boolean(server && (text !== (server.audience_captcha_text ?? defaultText)
    || button !== (server.audience_captcha_button_text ?? defaultButton)));
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => {
    onGuardChange?.(dirty ? leave => setPendingLeave(() => leave) : null);
    return () => onGuardChange?.(null);
  }, [dirty, onGuardChange]);
  useEffect(() => {
    if (!dirty) return;
    const before = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ""; };
    window.addEventListener("beforeunload", before);
    window.Telegram?.WebApp?.enableClosingConfirmation?.();
    return () => { window.removeEventListener("beforeunload", before); window.Telegram?.WebApp?.disableClosingConfirmation?.(); };
  }, [dirty]);

  async function update(next?: Change, reset = false): Promise<boolean> {
    if (inFlight.current) return false;
    inFlight.current = true; setBusy(true); setSaving(Boolean(next)); setError(""); setNotice("");
    const request = new AbortController(); controller.current = request;
    let mutationConfirmed = false;
    try {
      if (next) {
        if (JSON.stringify(retry.current?.body) !== JSON.stringify(next)) retry.current = { body: next, key: requestId() };
        await api<Setting>(`/bots/${bot.id}/audience-captcha`, {
          method: "PATCH", body: JSON.stringify(next), signal: request.signal,
          headers: { "Idempotency-Key": retry.current!.key },
        });
        mutationConfirmed = true; retry.current = null;
      }
      const result = (await api<{ bot: Setting }>(`/bots/${bot.id}`, { signal: request.signal })).bot;
      if (request.signal.aborted) return false;
      setServer(result); setConflict(false); failed.current = null;
      if (!dirty || reset || next?.text !== undefined) {
        setText(result.audience_captcha_text ?? defaultText);
        setButton(result.audience_captcha_button_text ?? defaultButton);
      }
      onSaved(result.audience_captcha_enabled);
      if (next) setNotice("Настройка сохранена.");
      return true;
    } catch (e) {
      if (!request.signal.aborted) {
        setError((e as Error).message); failed.current = mutationConfirmed ? null : next ?? null;
        setConflict(e instanceof ApiError && e.status === 409);
      }
      return false;
    } finally {
      inFlight.current = false;
      if (!request.signal.aborted) setBusy(false);
    }
  }
  async function save() {
    if (!text.trim() || text.trim().length > 1000 || !button.trim() || button.trim().length > 64) {
      setError("Введите текст капчи (до 1000 символов) и текст кнопки (до 64 символов)."); input.current?.focus(); return false;
    }
    return update({ enabled: server!.audience_captcha_enabled, text: text.trim(), button_text: button.trim(),
      revision: server!.audience_captcha_revision ?? 0 });
  }
  const enabled = server?.audience_captcha_enabled ?? bot.audience_captcha_enabled;
  return <details className="bot-audience-settings approval-page" onToggle={e => {
    if (e.currentTarget.open && !dirty) void update();
  }}>
    <summary>Дополнительные настройки</summary>
    <div className="bot-audience-body" aria-busy={busy}>
      <label className="approval-switch"><span>Капча при добавлении в базу</span>
        <Switch checked={enabled === true} disabled={busy || !server || Boolean(error)} aria-describedby={helpId}
          onChange={e => void update({ enabled: e.target.checked, revision: server?.audience_captcha_revision ?? 0 })}/>
      </label>
      <p id={helpId}>{!server ? "Настройка пока недоступна." : enabled === true ? "Новые подписчики подтверждают добавление вашей кнопкой. Приветствия отправляются независимо от капчи. Уже собранная база сохраняется."
        : "Заявители добавляются в базу без капчи. Уже собранная база сохраняется."}</p>
      <form noValidate className="bot-captcha-form" onSubmit={e => { e.preventDefault(); void save(); }}>
        <label htmlFor={messageId}>Текст капчи</label>
        <Textarea className="resize-none" id={messageId} ref={input} rows={4} maxLength={1000} value={text} disabled={busy || !server}
          aria-invalid={Boolean(error) && !text.trim()} aria-describedby={`${messageId}-help${error ? ` ${errorId}` : ""}`}
          onChange={e => { setText(e.target.value); setNotice(""); e.target.style.height="auto"; e.target.style.height=`${Math.max(120,Math.min(360,e.target.scrollHeight))}px`; }}/>
        <small id={`${messageId}-help`}>Ваш текст для подписчика. Например: «Подтвердите, что вам есть 18 лет».</small>
        <label htmlFor={buttonId}>Текст кнопки подтверждения</label>
        <Input id={buttonId} maxLength={64} value={button} disabled={busy || !server}
          aria-invalid={Boolean(error) && !button.trim()} aria-describedby={error ? errorId : undefined}
          onChange={e => { setButton(e.target.value); setNotice(""); }}/>
        <div className="bot-captcha-preview" aria-label="Предпросмотр капчи"><small>Так увидит подписчик</small>
          <p>{text || defaultText}</p><span className="bot-captcha-preview-button">{button || defaultButton}</span>
        </div>
        <div className="composer-actions"><Button type="submit" disabled={busy || !server || !dirty || conflict}>Сохранить капчу</Button>
          {dirty && <Button type="button" variant="ghost" disabled={busy} onClick={() => {
            setText(server?.audience_captcha_text ?? defaultText); setButton(server?.audience_captcha_button_text ?? defaultButton);
            setError(""); setConflict(false);
          }}>Отменить изменения</Button>}</div>
      </form>
      <p className="bot-audience-status" role="status">{busy ? <><Spinner/> {saving ? "Сохраняем…" : "Проверяем настройку…"}</> : notice}</p>
      {error && <Alert id={errorId} role="alert" variant="destructive">{error}
        <Button className="button ghost" disabled={busy} onClick={() => {
          if (conflict && dirty) setReloadConfirm(true);
          else void update(conflict ? undefined : failed.current ?? undefined, conflict);
        }}>{conflict ? "Загрузить текущую настройку" : "Повторить"}</Button>
      </Alert>}
      {reloadConfirm && <ExitDialog title="Загрузить текущую настройку?" busy={busy}
        description="Несохранённый текст будет заменён настройкой с сервера." saveLabel="Загрузить настройку"
        onSave={() => { setReloadConfirm(false); void update(undefined,true); }} onCancel={() => setReloadConfirm(false)}/>}
      {pendingLeave && <ExitDialog title="Сохранить изменения капчи?" busy={busy} error={error}
        onSave={() => { void save().then(ok => { if (ok) { onGuardChange?.(null); setPendingLeave(null); pendingLeave(); } }); }}
        onDiscard={() => { onGuardChange?.(null); setText(server?.audience_captcha_text ?? defaultText);
          setButton(server?.audience_captcha_button_text ?? defaultButton); setPendingLeave(null); pendingLeave(); }} onCancel={() => setPendingLeave(null)}/>}
    </div>
  </details>;
}
