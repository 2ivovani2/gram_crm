import React, { useEffect, useRef, useState } from "react";
import { api, ApiError, requestId } from "../api";
import { ChainComposer, ChainPreview, validateChain } from "./composer";
import { DraftConflictResolver } from "./draft-conflict";
import { ExitDialog } from "./exit-dialog";
import { delayLabel, hasPremium } from "./types";
import {DetailStrip, EditorStageRail} from "../miniapp-workspace";
import type { Chain, Step } from "./types";

export type Document = {
  flow: {
    id: number;
    name: string;
    kind: string;
    bot_id: number;
    bot_username: string;
    channel_ids: number[];
    max_steps: number;
    max_files: number;
  };
  version: {
    id: number;
    edit_revision: number;
    first_delay_seconds: number;
    button_style: string | null;
    auto_approve: boolean;
    publish_conflict?: boolean;
  };
  steps: Step[];
  channels: { id: number; title: string; can_invite_users: boolean; auto_approve?: boolean; approval_delay_seconds?: number }[];
};
function chainOf(doc: Document): Chain {
  return {
    first_delay_seconds: doc.version.first_delay_seconds,
    button_style: doc.version.button_style,
    steps: doc.steps,
  };
}
export function FlowEditor({
  flow,
  onClose,
  setupRequestId,
}: {
  flow: { id: number; name: string; kind: string };
  onClose: () => void;
  setupRequestId?: number;
}) {
  const readPath = setupRequestId ? `/setup/requests/${setupRequestId}/editor/${flow.id}` : `/editor/flows/${flow.id}`;
  const isScenario = flow.kind === "scenario";
  const [launched, setLaunched] = useState(false);
  const workspace = useRef<HTMLElement>(null);
  const [doc, setDoc] = useState<Document | null>(null),
    [chain, setChain] = useState<Chain | null>(null),
    [channels, setChannels] = useState<number[]>([]),
    [page, setPage] = useState<"edit" | "review">("edit");
  const [busy, setBusy] = useState(false),
    [uploading, setUploading] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [conflict, setConflict] = useState(false),
    [exit, setExit] = useState(false),
    [reloadConfirm, setReloadConfirm] = useState(false),
    [loaded, setLoaded] = useState(0);
  useEffect(() => {
    workspace.current?.closest(".modal")?.scrollTo({ top: 0 });
  }, [page]);
  const saved = useRef(""),
    retry = useRef<{ body: string; key: string } | null>(null),
    launchKey = useRef<{ body: string; key: string } | null>(null);
  const content = JSON.stringify({ chain });
  const dirty = !!doc && content !== saved.current;
  const current = useRef({ doc, dirty, busy });
  current.current = { doc, dirty, busy };
  const apply = (next: Document) => {
    setDoc(next);
    setChain(chainOf(next));
    saved.current = JSON.stringify({
      chain: chainOf(next),
    });
    setLoaded((n) => n + 1);
    setConflict(false);
  };
  const load = async (isCurrent = () => true) => {
    setBusy(true);
    setError("");
    try {
      const next = await api<Document>(readPath);
      if (!isCurrent()) return;
      apply(next);
      setChannels(next.flow.channel_ids);
    } catch (e) {
      if (isCurrent()) setError((e as Error).message);
    } finally {
      if (isCurrent()) setBusy(false);
    }
  };
  useEffect(() => {
    let active = true;
    void load(() => active);
    return () => { active = false; };
  }, [flow.id, setupRequestId]);
  useEffect(() => {
    let active = true;
    const refresh = async () => {
      if (document.visibilityState !== "visible" || current.current.busy || !current.current.doc) return;
      try {
        const next = await api<Document>(readPath);
        const latest = current.current;
        if (!active || latest.busy || !latest.doc ||
          (latest.doc.version.id === next.version.id && latest.doc.version.edit_revision === next.version.edit_revision)) return;
        if (latest.dirty) {
          setNotice("");
          setConflict(true);
          setError("Цепочка изменена в боте или другом окне. Ваши правки остались на экране; загрузите актуальную версию.");
        } else {
          apply(next);
          setChannels(next.flow.channel_ids);
          setPage("edit");
          setNotice("Загружены актуальные настройки цепочки");
        }
      } catch (e) {
        if (active) setError(`Не удалось проверить актуальные настройки: ${(e as Error).message}`);
      }
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      active = false;
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [flow.id, setupRequestId]);
  useEffect(() => {
    if (!dirty) return;
    const before = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", before);
    window.Telegram?.WebApp?.enableClosingConfirmation?.();
    return () => {
      window.removeEventListener("beforeunload", before);
      window.Telegram?.WebApp?.disableClosingConfirmation?.();
    };
  }, [dirty]);
  const save = async (): Promise<Document | null> => {
    if (!chain || !doc) return null;
    const problem = validateChain(chain, doc.flow.max_steps, doc.flow.max_files);
    if (problem) {
      setError(problem);
      setPage("edit");
      return null;
    }
    setBusy(true);
    setError("");
    setNotice("");
    const body = JSON.stringify({
      ...chain,
      button_style: chain.button_style ?? null,
      expected_revision: doc.version.edit_revision,
    });
    if (retry.current?.body !== body)
      retry.current = { body, key: requestId() };
    try {
      const next = await api<Document>(setupRequestId ? `/setup/requests/${setupRequestId}/drafts/${doc.version.id}` : `/editor/drafts/${doc.version.id}`, {
        method: "PUT",
        headers: { "Idempotency-Key": retry.current.key },
        body,
      });
      apply(next);
      setNotice("Черновик сохранён");
      retry.current = null;
      return next;
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 409) setConflict(true);
      return null;
    } finally {
      setBusy(false);
    }
  };
  const review = async () => {
    if (dirty) {
      if (!(await save())) return;
    } else if (chain) {
      const problem = validateChain(chain, doc?.flow.max_steps || 5, doc?.flow.max_files || 5);
      if (problem) {
        setError(problem);
        return;
      }
    }
    setPage("review");
    setNotice("");
    window.scrollTo({ top: 0, behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  };
  const launch = async () => {
    if (!doc || setupRequestId || (!isScenario && !channels.length) || doc.version.publish_conflict) return;
    setBusy(true);
    setError("");
    const body = JSON.stringify({
      expected_revision: doc.version.edit_revision,
      channel_ids: channels,
    });
    if (launchKey.current?.body !== body)
      launchKey.current = { body, key: requestId() };
    try {
      await api(`/editor/drafts/${doc.version.id}/launch`, {
        method: "POST",
        headers: { "Idempotency-Key": launchKey.current.key },
        body,
      });
      setLaunched(true);
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 409) setConflict(true);
    } finally {
      setBusy(false);
    }
  };
  const total =
    (chain?.first_delay_seconds || 0) +
    (chain?.steps
      .slice(0, -1)
      .reduce((sum, s) => sum + s.delay_after_seconds, 0) || 0);
  if (launched)
    return (
      <section className="flow-workspace">
        <h2>Цепочка запущена</h2>
        <p role="status">
          {isScenario ? "Новая версия сценария опубликована и проверена. Она запустится по новым событиям у пользователей, уже запустивших бота." : `Новая версия опубликована. Бот @${doc?.flow.bot_username} будет отправлять её участникам выбранных каналов.`}
        </p>
        <ul>
          {doc?.channels
            .filter((c) => channels.includes(c.id))
            .map((c) => (
              <li key={c.id}>{c.title}</li>
            ))}
        </ul>
        <button className="button primary" onClick={onClose}>
          Готово
        </button>
      </section>
    );
  return (
    <section className="flow-workspace" ref={workspace}>
      {doc && chain && (chain.steps.length > doc.flow.max_steps || chain.steps.reduce((n, step) => n + step.attachments.length, 0) > doc.flow.max_files) && (
        <p className="composer-error" role="status">
          Business закончился: новые доставки отправляют первые 5 сообщений и первые 5 файлов цепочки.
          Сохранить новую версию можно после продления Business или сокращения содержимого до лимита Free.
          Уже начатые доставки завершатся полностью.
        </p>
      )}
      <header className="workspace-heading">
        <div>
          <p className="editor-status">
            Черновик · {dirty ? "Есть несохранённые изменения" : "Сохранён"}
          </p>
          <h2>{flow.name}</h2>
          <p>{setupRequestId ? "Изолированный черновик заявки. Владелец проверит и опубликует весь пакет." : isScenario ? "Сообщения запускаются по настроенному событию." : "Настройте сообщения под свой канал."}</p>
        </div>
        <button
          type="button"
          disabled={busy || uploading}
          onClick={() => (dirty ? setExit(true) : onClose())}
        >
          Закрыть
        </button>
      </header>
      {doc?.version.publish_conflict && !setupRequestId && (dirty ? <p className="composer-notice" role="status">Сохраните изменения черновика, затем сравните его с версией настройщика.</p> : <DraftConflictResolver flowId={flow.id} onResolved={next=>{apply(next);setPage("edit");setNotice("Конфликт разрешён. Публикация остаётся отдельным действием.");}}/>)}
      {error && (
        <div role="alert" className="composer-error">
          {error}
          {conflict && (
            <button
              type="button"
              onClick={() => setReloadConfirm(true)}
            >
              Загрузить актуальную версию
            </button>
          )}
        </div>
      )}
      {notice && (
        <p role="status" className="composer-notice">
          {notice}
        </p>
      )}
      {reloadConfirm && <ExitDialog title="Загрузить актуальную версию?" description="Несохранённые правки на этом экране будут отменены после загрузки. Вы можете продолжить редактирование и сохранить свой текст отдельно." busy={busy} saveLabel="Загрузить актуальную версию" onSave={()=>{setReloadConfirm(false);void load()}} onCancel={()=>setReloadConfirm(false)}/>}
      {exit && (
        <ExitDialog
          title="Сохранить изменения перед выходом?"
          busy={busy}
          onSave={async () => {
            if (await save()) onClose();
          }}
          onDiscard={onClose}
          onCancel={() => setExit(false)}
        />
      )}
      {!doc || !chain ? (
        <p role="status">
          {busy ? "Загружаем черновик…" : "Не удалось загрузить черновик"}{" "}
          {!busy && <button onClick={() => void load()}>Повторить</button>}
        </p>
      ) : (
        <>
          <div className="workspace-editor-overview"><DetailStrip items={[{label:"Отправляющий бот",value:`@${doc.flow.bot_username}`},{label:"Сообщения",value:`${chain.steps.length} из ${doc.flow.max_steps}`},{label:setupRequestId?"Режим":isScenario?"Запуск":"Каналы для запуска",value:setupRequestId?"Черновик заявки":isScenario?"По событию":channels.length||"Выберите при проверке"}]}/></div>
          <EditorStageRail page={page} busy={busy||uploading} onEdit={()=>setPage("edit")} onReview={()=>void review()}/>
          {page === "edit" ? (
            <fieldset
              disabled={busy || uploading}
              inert={busy || uploading}
              className="workspace-fields"
            >
              <div className="composer-layout">
                <div>
                  <label className="chain-color-field">Цвет всех кнопок цепочки
                    <select value={chain.button_style ?? "individual"} onChange={event => setChain({...chain, button_style: event.target.value === "individual" ? null : event.target.value})}>
                      <option value="individual">Индивидуальные цвета</option>
                      <option value="default">Стандартный</option>
                      <option value="primary">Синий</option>
                      <option value="success">Зелёный</option>
                      <option value="danger">Красный</option>
                    </select>
                    <small>Общий цвет применяется ко всем кнопкам, включая добавленные позже.</small>
                  </label>
                  <ChainComposer
                    problem={error}
                    key={loaded}
                    value={chain}
                    onChange={setChain}
                    scope="owner"
                    uploadPath={setupRequestId ? `/setup/requests/${setupRequestId}/media` : undefined}
                    allowSubscribe={doc.channels.length > 0}
                    maxSteps={doc.flow.max_steps}
                    maxFiles={doc.flow.max_files}
                    onBusyChange={setUploading}
                  />
                </div>
                <div className="desktop-preview">
                  <h3>Как выглядит цепочка</h3>
                  <ChainPreview
                    chain={chain}
                    scope="owner"
                  />
                </div>
              </div>
            </fieldset>
          ) : (
            <div className="composer-layout">
              <div>
                <h3>{setupRequestId ? "Проверка черновика заявки" : "Проверка перед запуском"}</h3>
                <p>
                  Отправляющий бот: <strong>@{doc.flow.bot_username}</strong>
                </p>
                {!setupRequestId && !isScenario && <fieldset className="channel-picker">
                  <legend>Каналы для этой цепочки</legend>
                  {doc.channels.length ? (
                    doc.channels.map((c) => (
                      <label key={c.id}>
                        <input
                          type="checkbox"
                          disabled={busy}
                          checked={channels.includes(c.id)}
                          onChange={(e) =>
                            setChannels(
                              e.target.checked
                                ? [...channels, c.id]
                                : channels.filter((id) => id !== c.id),
                            )
                          }
                        />
                        <span>{c.title}</span>
                      </label>
                    ))
                  ) : (
                    <p>
                      У бота пока нет каналов. Подключите канал в owner-боте;
                      черновик уже сохранён.
                    </p>
                  )}
                </fieldset>}
                {!setupRequestId && !isScenario && !channels.length && (
                  <p className="composer-notice">
                    Выберите хотя бы один канал для запуска. Черновик можно
                    оставить на потом.
                  </p>
                )}
                {!setupRequestId && flow.kind === "welcome" && (
                  <details className="editor-settings">
                    <summary>
                      {total <= 240
                        ? "Цепочка отправится до принятия заявки"
                        : "Перед отправкой потребуется разрешение пользователя"}
                    </summary>
                    <p>
                      {total <= 240
                        ? "Все сообщения укладываются в доступное время отправки по заявке."
                        : "Участник сначала получит предложение разрешить сообщения. Полная цепочка запустится после его подтверждения."}
                    </p>
                    {doc.channels.filter(c => channels.includes(c.id)).map(c => <p key={c.id}>
                      {c.title}: {c.auto_approve ? `автоприём, задержка ${delayLabel(c.approval_delay_seconds || 0)}` : "ручной приём"}.
                    </p>)}
                    {total > 240 && doc.channels.some(c => channels.includes(c.id) && c.auto_approve) && (
                      <p>
                        Без подтверждения разрешения полная цепочка не запустится.
                        Приём заявки произойдёт по настройкам выбранного канала.
                      </p>
                    )}
                    {total > 240 &&
                      channels.some(
                        (id) =>
                          doc.channels.find((c) => c.id === id)
                            ?.can_invite_users === false,
                      ) && (
                        <p>
                          У бота нет права приглашать пользователей в один из
                          выбранных каналов. Проверьте права перед запуском.
                        </p>
                      )}
                  </details>
                )}
                {hasPremium(chain) && (
                  <p className="composer-notice">
                    Содержит Premium-эмодзи. Для их отправки у владельца
                    отправляющего бота должен быть Telegram Premium либо у бота
                    — дополнительный username, приобретённый на Fragment.
                    Premium администратора каталога не передаётся клиентским
                    ботам; тариф Gramly Business этого ограничения не снимает.
                    Отображение в предпросмотре не подтверждает возможности
                    вашего бота.
                  </p>
                )}
              </div>
              <div>
                <h3>Предпросмотр</h3>
                <ChainPreview chain={chain} scope="owner" />
              </div>
            </div>
          )}
          <footer className="editor-footer">
            <span role="status">
              {busy
                ? "Сохраняем…"
                : uploading
                  ? "Загружаем файл…"
                  : dirty
                    ? "Изменения ещё не сохранены"
                    : "Черновик сохранён"}
            </span>
            <div className="composer-actions">
              <button
                className="button ghost"
                disabled={busy || uploading || conflict}
                onClick={() => void save()}
              >
                Сохранить черновик
              </button>
              {page === "edit" ? (
                <button
                  className="button primary"
                  disabled={busy || uploading || conflict}
                  onClick={() => void review()}
                >
                  Далее: предпросмотр
                </button>
              ) : (
                <button
                  className="button primary"
                  disabled={busy || uploading || (!setupRequestId && !isScenario && !channels.length) || conflict || (!setupRequestId && !!doc.version.publish_conflict)}
                  onClick={() => setupRequestId ? onClose() : void launch()}
                >
                  {setupRequestId ? "Готово: к заявке" : isScenario ? "Опубликовать и включить сценарий" : "Запустить на выбранных каналах"}
                </button>
              )}
            </div>
          </footer>
        </>
      )}
    </section>
  );
}
