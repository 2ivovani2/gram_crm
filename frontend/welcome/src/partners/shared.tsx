import React, { useEffect, useRef, useState } from "react";
import { Alert, Button, Dialog, Spinner } from "@santi020k/lumen-react";
import { ApiScope, date, mutationKey, partnersApi, PartnersError } from "./api";

export function StatisticsNotice({ stale, collected_at }: { stale?: boolean; collected_at?: string | null }) {
  if (!stale) return null;
  return (
    <Alert variant="warning" role="status" aria-label="Актуальность статистики">
      <p>Статистика устарела. {collected_at ? <>Последний замер: <time dateTime={collected_at}>{date(collected_at)}</time> (Москва).</> : "Время последнего замера не указано."}</p>
    </Alert>
  );
}

export function ErrorNotice({
  error,
  retry,
}: {
  error: string;
  retry?: () => void;
}) {
  return (
    <Alert variant="destructive" className="partners-error" role="alert">
      <p>{error}</p>
      {retry && (
        <Button variant="outline" onClick={retry}>
          Повторить загрузку
        </Button>
      )}
    </Alert>
  );
}
export function Loading() {
  return (
    <p className="partners-loading" role="status">
      <Spinner /> Загружаем данные…
    </p>
  );
}
export function Empty({ children }: { children: React.ReactNode }) {
  return (
    <div className="partners-empty">
      <h3>Пока ничего нет</h3>
      <p>{children}</p>
    </div>
  );
}
export function useResource<T>(path: string, admin: ApiScope = false) {
  const [data, setData] = useState<T | null>(null),
    [error, setError] = useState(""),
    [status,setStatus]=useState<number|null>(null),
    [busy, setBusy] = useState(true),
    [version, setVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setBusy(true);
    setError("");setStatus(null);
    setData(null);
    partnersApi<T>(path, { signal: controller.signal }, admin)
      .then((value) => {
        if (!controller.signal.aborted) setData(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) {
          setStatus(e instanceof PartnersError?e.status:null);
          setError(
            e instanceof Error ? e.message : "Не удалось загрузить данные",
          );
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setBusy(false);
      });
    return () => controller.abort();
  }, [path, admin, version]);
  return { data, error, status, busy, reload: () => setVersion((v) => v + 1) };
}
// Keep one idempotency key for an unchanged payload after network ambiguity.
export function useMutation(admin: ApiScope = false) {
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [success, setSuccess] = useState("");
  const pending = useRef<{ body: string; key: string } | null>(null);
  const run = async <T,>(
    path: string,
    body: unknown,
    method = "POST",
  ): Promise<T | null> => {
    const payload =
      body instanceof FormData
        ? Array.from(body.entries()).map(([key, value]) => [
            key,
            value instanceof File
              ? {
                  name: value.name,
                  size: value.size,
                  lastModified: value.lastModified,
                }
              : value,
          ])
        : body;
    const signature = JSON.stringify({ path, method, body: payload });
    if (!pending.current || pending.current.body !== signature)
      pending.current = { body: signature, key: mutationKey() };
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      const result = await partnersApi<T>(
        path,
        {
          method,
          body: body instanceof FormData ? body : JSON.stringify(body),
          headers: { "Idempotency-Key": pending.current.key },
        },
        admin,
      );
      pending.current = null;
      setSuccess("Сохранено");
      return result;
    } catch (e) {
      setError(
        `${e instanceof PartnersError && e.status === 409 ? "Данные изменились или действие уже недоступно. Загрузите актуальные настройки. " : ""}${e instanceof Error ? e.message : "Не удалось сохранить"}`,
      );
      return null;
    } finally {
      setBusy(false);
    }
  };
  return {
    busy,
    error,
    success,
    run,
    clear: () => {
      setError("");
      setSuccess("");
    },
  };
}
export function Confirm({
  title,
  children,
  busy,
  disabled = false,
  confirmLabel = "Подтвердить",
  confirmVariant = "default",
  onCancel,
  onConfirm,
}: {
  title: string;
  children: React.ReactNode;
  busy: boolean;
  disabled?: boolean;
  confirmLabel?: string;
  confirmVariant?: "default" | "destructive";
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const returnFocus = useRef<HTMLElement | null>(
    typeof document !== "undefined" && document.activeElement instanceof HTMLElement
      ? document.activeElement : null,
  );
  useEffect(() => () => {
    if (returnFocus.current?.isConnected) returnFocus.current.focus({ preventScroll: true });
  }, []);
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onCancel();
      }}
      className="partners-dialog"
      aria-label={title}
    >
      <h2>{title}</h2>
      <div>{children}</div>
      <div className="partners-actions">
        <Button variant="outline" disabled={busy} onClick={onCancel}>
          Отмена
        </Button>
        <Button variant={confirmVariant} loading={busy} disabled={disabled} onClick={onConfirm}>
          {confirmLabel}
        </Button>
      </div>
    </Dialog>
  );
}
export function Pagination({
  page,
  total,
  pageSize,
  onChange,
}: {
  page: number;
  total: number;
  pageSize: number;
  onChange: (n: number) => void;
}) {
  return (
    <nav className="partners-pagination" aria-label="Страницы списка">
      <Button
        variant="outline"
        disabled={page <= 1}
        onClick={() => onChange(page - 1)}
      >
        Назад
      </Button>
      <span aria-live="polite">
        {page} / {Math.max(1, Math.ceil(total / pageSize))}
      </span>
      <Button
        variant="outline"
        disabled={page * pageSize >= total}
        onClick={() => onChange(page + 1)}
      >
        Далее
      </Button>
    </nav>
  );
}
