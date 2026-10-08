import React, { useEffect, useId, useRef, useState } from "react";
import { Alert, Button, Spinner, Switch } from "@santi020k/lumen-react";
import { api, requestId } from "./api";

type Setting = { bot_id: number; audience_captcha_enabled: boolean };

export function BotAudienceSettings({ bot, onSaved }: {
  bot: { id: number; username: string; audience_captcha_enabled?: boolean };
  onSaved: (enabled: boolean) => void;
}) {
  const helpId = useId();
  const [enabled, setEnabled] = useState<boolean | null>(bot.audience_captcha_enabled ?? null);
  const [busy, setBusy] = useState(false), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false);
  const [failedValue, setFailedValue] = useState<boolean | null>(null);
  const inFlight = useRef(false), controller = useRef<AbortController | null>(null);
  const retry = useRef<{ enabled: boolean; key: string } | null>(null);
  useEffect(() => () => controller.current?.abort(), []);

  async function update(next?: boolean) {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setSaving(next !== undefined); setError(""); setNotice("");
    const request = new AbortController(); controller.current = request;
    let mutationConfirmed = false;
    try {
      if (next !== undefined && retry.current?.enabled !== next) retry.current = { enabled: next, key: requestId() };
      if (next !== undefined) {
        await api<Setting>(`/bots/${bot.id}/audience-captcha`, {
          method: "PATCH", body: JSON.stringify({ enabled: next }), signal: request.signal,
          headers: { "Idempotency-Key": retry.current!.key },
        });
        mutationConfirmed = true; retry.current = null;
      }
      // An idempotent replay acknowledges the original write. Read the current
      // value in case the owner bot changed it since that write.
      const result = (await api<{ bot: Setting }>(`/bots/${bot.id}`, { signal: request.signal })).bot;
      if (request.signal.aborted) return;
      setEnabled(result.audience_captcha_enabled); setFailedValue(null);
      onSaved(result.audience_captcha_enabled);
      if (next !== undefined) setNotice("Настройка сохранена.");
    } catch (e) {
      if (!request.signal.aborted) {
        setError((e as Error).message); setFailedValue(mutationConfirmed ? null : next ?? null);
      }
    } finally {
      inFlight.current = false;
      if (!request.signal.aborted) setBusy(false);
    }
  }

  return <details className="bot-audience-settings approval-page" onToggle={e => {
    if (e.currentTarget.open) void update();
  }}>
    <summary>Дополнительные настройки</summary>
    <div className="bot-audience-body" aria-busy={busy}>
      <label className="approval-switch"><span>Капча при добавлении в базу</span>
        <Switch checked={enabled === true} disabled={busy || enabled === null || Boolean(error)} aria-describedby={helpId}
          onChange={e => void update(e.target.checked)}/>
      </label>
      <p id={helpId}>{enabled === true
        ? "Новые подписчики проходят капчу после личного запуска бота. Уже собранная база сохраняется."
        : enabled === false
          ? "После личного запуска /start человек сразу добавляется в доступную базу. Уже собранная база сохраняется."
          : "Настройка пока недоступна."}</p>
      <p className="bot-audience-status" role="status">{busy ? <><Spinner/> {saving ? "Сохраняем…" : "Проверяем настройку…"}</> : notice}</p>
      {error && <Alert role="alert" variant="destructive">{error}
        <Button className="button ghost" disabled={busy} onClick={() => void update(failedValue ?? undefined)}>Повторить</Button>
      </Alert>}
    </div>
  </details>;
}
