import React, { useEffect, useRef } from "react";

export function ExitDialog({
  title,
  busy,
  onSave,
  onDiscard,
  onCancel,
  description,
  saveLabel = "Сохранить и выйти",
  cancelLabel = "Продолжить редактирование",
  error,
}: {
  title: string;
  busy: boolean;
  onSave: () => void;
  onDiscard?: () => void;
  onCancel: () => void;
  description?: string;
  saveLabel?: string;
  cancelLabel?: string;
  error?: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    node?.showModal();
    node?.querySelector<HTMLElement>("[data-cancel]")?.focus();
    return () => { node?.close(); if (trigger?.isConnected) trigger.focus({preventScroll:true}); };
  }, []);
  return (
    <dialog
      ref={dialog}
      className="exit-confirm"
      aria-label={onDiscard ? "Несохранённые изменения" : title}
      aria-busy={busy}
      tabIndex={-1}
      onKeyDown={(event) => {
        if (event.key !== "Tab") return;
        const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button:not(:disabled)"));
        const first = buttons[0], last = buttons[buttons.length - 1];
        if (!first) { event.preventDefault(); event.currentTarget.focus(); }
        else if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }}
      onCancel={(e) => {
        e.preventDefault();
        e.stopPropagation();
        if (!busy) onCancel();
      }}
    >
      <h3>{title}</h3>
      {description && <p>{description}</p>}
      {error && <p className="composer-error" role="alert">{error}</p>}
      <div className="composer-actions">
        <button disabled={busy} onClick={onSave}>
          {busy ? onDiscard ? "Сохраняем…" : "Выполняем…" : saveLabel}
        </button>
        {onDiscard && <button disabled={busy} onClick={onDiscard}>
          Выйти без сохранения
        </button>}
        <button data-cancel disabled={busy} onClick={onCancel}>
          {cancelLabel}
        </button>
      </div>
    </dialog>
  );
}
export type LeaveGuard = (leave: () => void) => void;
