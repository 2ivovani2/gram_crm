import React, { lazy, Suspense, useEffect, useRef } from "react";
const FlowEditor = lazy(() =>
  import("./flow-editor").then((m) => ({ default: m.FlowEditor })),
);
export function FlowDialog({
  flow,
  onClose,
  setupRequestId,
}: {
  flow: { id: number; name: string; kind: string };
  onClose: () => void;
  setupRequestId?: number;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);
  return (
    <dialog
      className="modal"
      ref={dialog}
      aria-label="Редактор цепочки"
      onCancel={(event) => {
        if (event.target !== event.currentTarget) return;
        event.preventDefault();
        const close = dialog.current?.querySelector<HTMLButtonElement>(
          ".workspace-heading>button",
        );
        if (close) close.click();
        else onClose();
      }}
    >
      <Suspense fallback={<p role="status">Загружаем редактор…</p>}>
        <FlowEditor
          flow={flow}
          onClose={onClose}
          setupRequestId={setupRequestId}
        />
      </Suspense>
    </dialog>
  );
}
