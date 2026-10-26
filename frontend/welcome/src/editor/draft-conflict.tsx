import React, { useEffect, useState } from "react";
import { api, requestId } from "../api";
import { ContentComparison, type ContentSnapshot } from "../content-comparison";
import { ExitDialog } from "./exit-dialog";
import type { Document } from "./flow-editor";

type Comparison = {
  current: ContentSnapshot;
  draft: ContentSnapshot;
  revision: number;
  conflict: boolean;
};
export function DraftConflictResolver({
  flowId,
  onResolved,
}: {
  flowId: number;
  onResolved: (value: Document) => void;
}) {
  const [data, setData] = useState<Comparison | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const [choice, setChoice] = useState<"keep_draft" | "use_published" | null>(
    null,
  );
  async function load() {
    setBusy(true);
    setError("");
    try {
      setData(await api<Comparison>(`/editor/flows/${flowId}/conflict`));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    void load();
  }, [flowId]);
  async function resolve() {
    if (!data || !choice) return;
    setBusy(true);
    setError("");
    try {
      const next = await api<Document>(`/editor/flows/${flowId}/conflict`, {
        method: "POST",
        headers: { "Idempotency-Key": requestId() },
        body: JSON.stringify({
          expected_revision: data.revision,
          published_id: data.current.version_id,
          choice,
        }),
      });
      onResolved(next);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="feature-workspace">
      <div className="feature-panel">
        <h3>Настройщик обновил опубликованную цепочку</h3>
        <p>
          Ваш прежний черновик сохранён отдельно. Сравните версии и выберите, с
          какой продолжить. Публикация будет отдельным действием.
        </p>
        {error && (
          <p className="composer-error" role="alert">
            {error}
            <button onClick={() => void load()}>Обновить сравнение</button>
          </p>
        )}
        {busy && !data && <p role="status">Загружаем версии…</p>}
        {data && (
          <div className="request-actions">
            <button
              className="button acid"
              disabled={busy}
              onClick={() => setChoice("keep_draft")}
            >
              Продолжить с моим черновиком
            </button>
            <button
              className="button ghost"
              disabled={busy}
              onClick={() => setChoice("use_published")}
            >
              Взять опубликованную версию
            </button>
          </div>
        )}
      </div>
      {data && (
        <ContentComparison
          proposalLabel="Ваш сохранённый черновик"
          flows={[
            {
              id: flowId,
              name: data.current.name || "Цепочка",
              kind: data.current.kind || "welcome",
              removed: false,
              before: data.current,
              current: data.current,
              proposed: data.draft,
            },
          ]}
        />
      )}
      {choice && (
        <ExitDialog
          title={
            choice === "keep_draft"
              ? "Продолжить с вашим черновиком?"
              : "Создать черновик из опубликованной версии?"
          }
          description={
            choice === "keep_draft"
              ? "Вы подтверждаете сравнение. Ваши сообщения сохранятся; опубликованная версия пока не изменится."
              : "Прежний черновик сохранится в истории, а редактор откроет копию опубликованной версии."
          }
          busy={busy}
          error={error}
          saveLabel="Подтвердить выбор"
          onSave={() => void resolve()}
          onCancel={() => setChoice(null)}
        />
      )}
    </section>
  );
}
