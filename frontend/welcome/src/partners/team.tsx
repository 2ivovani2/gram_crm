import {useUrlState,updateUrl} from "../url-state";
import {RecordFilters} from "./record-filters";
import React, { useEffect, useRef, useState } from "react";
import { Button, Card } from "@santi020k/lumen-react";
import {
  allowed,
  Bot,
  ApiScope,
  Assignment,
  Content,
  Cycle,
  date,
  decimalAtLeast,
  FinanceSettings,
  Media,
  Page,
  TeamAccess,
  TeamNotification,
  usd,
} from "./api";
import {
  Confirm,
  Empty,
  ErrorNotice,
  Loading,
  Pagination,
  useMutation,
  useResource,
} from "./shared";

export type TeamPanelName =
  | "Комплекты"
  | "Назначения"
  | "Уведомления"
  | "Расчёты";
export const teamPanels: Array<[TeamPanelName, string]> = [
  ["Комплекты", "content.view"],
  ["Назначения", "content.view"],
  ["Уведомления", "content.view"],
  ["Расчёты", "pricing.manage"],
];
type PanelProps = {
  scope: ApiScope;
  access: TeamAccess;
  onDirty?: (value: boolean) => void;
  onAccessRefresh?: () => void;
};
const states: Record<string, string> = {
  draft: "Черновик",
  published: "Опубликован",
  archived: "В архиве",
  deleted: "Удалён",
};
function BundlePreview({ item }: { item: Content }) {
  const [open, setOpen] = useState(false);
  const urls = item.preview_urls?.length
    ? item.preview_urls
    : item.preview_url
      ? [item.preview_url]
      : [];
  return (
    <details
      className="partners-bundle-preview"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>
        {item.media_ids?.length || urls.length} видео · версия{" "}
        {item.publication_version || 1}
      </summary>
      {open && (
        <div className="partners-video-grid">
          {urls.map((url, i) => (
            <video
              key={url}
              controls
              preload="none"
              src={url}
              aria-label={`Видео ${i + 1}: ${item.title}`}
            />
          ))}
        </div>
      )}
    </details>
  );
}
function ConflictRefresh({
  error,
  reload,
}: {
  error: string;
  reload: () => void;
}) {
  return error ? (
    <>
      <ErrorNotice error={error} />
      <Button variant="outline" onClick={reload}>
        Отменить изменения и обновить
      </Button>
    </>
  ) : null;
}

export function Bundles({ scope, access, onDirty }: PanelProps) {
  const [page, setPage] = useUrlState<number>("partners_catalog_page",1),
    [q] = useUrlState<string>("partners_catalog_q",""),
    [status] = useUrlState<string>("partners_catalog_status","all"),
    [creating, setCreating] = useState(false),
    [title, setTitle] = useState(""),
    [description, setDescription] = useState(""),
    [order, setOrder] = useState("0");
  const [uploads, setUploads] = useState<Array<{ file: File; media?: Media }>>(
      [],
    ),
    [validation, setValidation] = useState("");
  const [edit, setEdit] = useState<Content | null>(null),
    [action, setAction] = useState("edit"),
    [reason, setReason] = useState(""),
    [price, setPrice] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const r = useResource<Page<Content>>(`/catalog?${new URLSearchParams({page:String(page),q,status})}`, scope),
    upload = useMutation(scope),
    mutation = useMutation(scope);
  const can = (p: string) => allowed(access, p),
    busy = upload.busy || mutation.busy;
  const reset = () => {
    setCreating(false);
    setTitle("");
    setDescription("");
    setOrder("0");
    setUploads([]);
    setValidation("");
    if (input.current) input.current.value = "";
    upload.clear();
    mutation.clear();
    onDirty?.(false);
  };
  const refresh = () => {
    setEdit(null);
    mutation.clear();
    r.reload();
  };
  const open = (item: Content, next: string) => {
    setEdit({ ...item });
    setAction(next);
    setReason("");
    setPrice(item.price_usd || "");
    mutation.clear();
  };
  const saveUpload = async () => {
    for (let i = 0; i < uploads.length; i++) {
      if (uploads[i].media) continue;
      const form = new FormData();
      form.set("file", uploads[i].file);
      const result = await upload.run<Media>("/media", form);
      if (!result) break;
      setUploads((current) =>
        current.map((entry, index) =>
          index === i ? { ...entry, media: result } : entry,
        ),
      );
    }
  };
  return (
    <>
      <div className="partners-section-heading">
        <div>
          <h2>Комплекты видео</h2>
          <small>После создания состав и порядок видео не меняются.</small>
        </div>
        <div className="partners-actions">
          <Button variant="outline" onClick={r.reload}>
            Обновить
          </Button>
          {can("content.edit") && !creating && (
            <Button
              onClick={() => {
                upload.clear();
                mutation.clear();
                setCreating(true);
              }}
            >
              Новый комплект
            </Button>
          )}
        </div>
      </div>
      <RecordFilters key={q+status} path="catalog" dates={false} selection={{q,status,from:"",to:""}}/>
      {creating && can("content.edit") && (
        <form
          noValidate
          className="partners-team-form"
          onChange={() => onDirty?.(true)}
          onSubmit={async (e) => {
            e.preventDefault();
            if (
              !title.trim() ||
              !uploads.length ||
              uploads.some((x) => !x.media)
            )
              return;
            const result = await mutation.run<Content>("/catalog", {
              title: title.trim(),
              description,
              sort_order: Number(order),
              media_ids: uploads.map((x) => x.media!.id),
            });
            if (result) {
              reset();
              page === 1 ? r.reload() : setPage(1);
            }
          }}
        >
          <h3>Новый комплект</h3>
          <label>
            Название
            <input
              required
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>
          <label>
            Описание
            <textarea
              className="resize-none"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </label>
          <label>
            Порядок
            <input
              type="number"
              value={order}
              onChange={(e) => setOrder(e.target.value)}
            />
          </label>
          <label>
            Видео MP4 до 20 МиБ каждый
            <input
              type="file"
              multiple
              accept="video/mp4,.mp4"
              ref={input}
              disabled={busy}
              onChange={(e) => {
                const files = Array.from(e.target.files || []);
                if (
                  files.some(
                    (f) =>
                      f.size > 20 * 1024 * 1024 ||
                      !f.name.toLowerCase().endsWith(".mp4"),
                  )
                ) {
                  setValidation(
                    "Выберите MP4 не больше 20 МиБ каждый. Формат дополнительно проверит сервер.",
                  );
                  return;
                }
                setValidation("");
                setUploads((current) => [
                  ...current,
                  ...files.map((file) => ({ file })),
                ]);
              }}
            />
          </label>
          {validation && <ErrorNotice error={validation} />}
          {uploads.length > 0 && (
            <ol className="partners-upload-list">
              {uploads.map((entry, i) => (
                <li key={`${i}-${entry.file.name}`}>
                  <span>
                    {entry.file.name}
                    <small>
                      {entry.media ? "Загружено" : "Ожидает загрузки"}
                    </small>
                  </span>
                  <Button
                    variant="ghost"
                    disabled={busy}
                    onClick={() =>
                      setUploads((current) =>
                        current.filter((_, index) => index !== i),
                      )
                    }
                    aria-label={`Убрать видео ${i + 1}`}
                  >
                    Убрать
                  </Button>
                </li>
              ))}
            </ol>
          )}
          <small>
            Загружено {uploads.filter((x) => x.media).length} из{" "}
            {uploads.length}. Состав фиксируется при сохранении; цена задаётся
            отдельно.
          </small>
          {upload.error && <ErrorNotice error={upload.error} />}
          {mutation.error && <ErrorNotice error={mutation.error} />}
          <div className="partners-actions">
            <Button
              variant="outline"
              onClick={() => void saveUpload()}
              loading={upload.busy}
              disabled={busy || !uploads.some((x) => !x.media)}
            >
              Загрузить видео
            </Button>
            <Button
              type="submit"
              loading={mutation.busy}
              disabled={
                busy ||
                !title.trim() ||
                !uploads.length ||
                uploads.some((x) => !x.media)
              }
            >
              Сохранить черновик
            </Button>
            <Button variant="ghost" disabled={busy} onClick={reset}>
              Отменить
            </Button>
          </div>
        </form>
      )}
      {r.busy&&!r.data ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data && (
          <>
            {!r.data.items.length ? (
              <Empty>Комплектов пока нет.</Empty>
            ) : (
              <div className="partners-bundle-list">
                {r.data.items.map((item) => (
                  <Card key={item.id}>
                    <div className="partners-section-heading">
                      <div>
                        <h3>{item.title}</h3>
                        <small>
                          {states[item.state] || item.state} · порядок{" "}
                          {item.sort_order}
                        </small>
                      </div>
                      <b>
                        {item.price_usd == null
                          ? "Цена не задана"
                          : usd(item.price_usd)}
                      </b>
                    </div>
                    {item.description && <p>{item.description}</p>}
                    <BundlePreview item={item} />
                    <div className="partners-actions">
                      {can("content.edit") && item.state !== "deleted" && (
                        <Button
                          variant="outline"
                          onClick={() => open(item, "edit")}
                        >
                          Редактировать
                        </Button>
                      )}
                      {can("pricing.manage") && item.state !== "deleted" && (
                        <Button
                          variant="outline"
                          onClick={() => open(item, "price")}
                        >
                          Задать цену
                        </Button>
                      )}
                      {can("content.publish") &&
                        ["draft", "archived"].includes(item.state) && (
                          <Button
                            disabled={item.price_usd == null}
                            onClick={() => open(item, "published")}
                          >
                            Опубликовать
                          </Button>
                        )}
                      {can("content.archive") &&
                        ["draft", "published"].includes(item.state) && (
                          <Button
                            variant="outline"
                            onClick={() => open(item, "archived")}
                          >
                            В архив
                          </Button>
                        )}
                      {can("content.delete") && item.state !== "deleted" && (
                        <Button
                          variant="destructive"
                          onClick={() => open(item, "deleted")}
                        >
                          Удалить
                        </Button>
                      )}
                    </div>
                    {item.price_usd == null && can("content.publish") && (
                      <small>Для публикации сначала нужна цена.</small>
                    )}
                  </Card>
                ))}
              </div>
            )}
            <Pagination
              page={page}
              total={r.data.total}
              pageSize={r.data.page_size}
              onChange={setPage}
            />
          </>
        )
      )}
      {edit && (
        <Confirm
          title={
            action === "edit"
              ? "Изменить комплект?"
              : action === "price"
                ? "Изменить цену?"
                : action === "published"
                  ? "Опубликовать комплект?"
                  : action === "archived"
                    ? "Убрать комплект в архив?"
                    : "Удалить комплект?"
          }
          busy={mutation.busy}
          confirmVariant={action === "deleted" ? "destructive" : "default"}
          disabled={
            !reason.trim() ||
            (action === "price" && !decimalAtLeast(price, 1)) ||
            (action === "edit" && !edit.title.trim())
          }
          onCancel={() => setEdit(null)}
          onConfirm={async () => {
            const body =
              action === "price"
                ? { price_usd: price, revision: edit.revision, reason }
                : action === "edit"
                  ? {
                      title: edit.title,
                      description: edit.description,
                      sort_order: edit.sort_order,
                      revision: edit.revision,
                      reason,
                    }
                  : { state: action, revision: edit.revision, reason };
            const result = await mutation.run(
              `/catalog/${edit.id}${action === "price" ? "/price" : ""}`,
              body,
              "PATCH",
            );
            if (result) refresh();
          }}
        >
          <div className="partners-team-form">
            {action === "edit" ? (
              <>
                <label>
                  Название
                  <input
                    value={edit.title}
                    onChange={(e) =>
                      setEdit({ ...edit, title: e.target.value })
                    }
                  />
                </label>
                <label>
                  Описание
                  <textarea
                    className="resize-none"
                    value={edit.description || ""}
                    onChange={(e) =>
                      setEdit({ ...edit, description: e.target.value })
                    }
                  />
                </label>
                <label>
                  Порядок
                  <input
                    type="number"
                    value={edit.sort_order}
                    onChange={(e) =>
                      setEdit({ ...edit, sort_order: Number(e.target.value) })
                    }
                  />
                </label>
                <small>
                  Видео неизменяемы. Для другого состава создайте новый
                  комплект.
                </small>
              </>
            ) : action === "price" ? (
              <>
                <label>
                  Цена, USD
                  <input
                    required
                    aria-invalid={price !== "" && !decimalAtLeast(price, 1)}
                    inputMode="decimal"
                    value={price}
                    onChange={(e) => setPrice(e.target.value.replace(",", "."))}
                  />
                </label>
                <p>
                  Цена действует для новых заказов. Уже созданные заказы
                  сохраняют свой расчёт.
                </p>
              </>
            ) : (
              <p>
                {edit.title}.{" "}
                {action === "published"
                  ? "Комплект станет доступен для назначения. Видео автоматически не рассылаются."
                  : "Текущая публикация перестанет быть доступна для новых покупок. История сохранится."}
              </p>
            )}
            <label>
              Причина
              <input
                required
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            <ConflictRefresh error={mutation.error} reload={refresh} />
          </div>
        </Confirm>
      )}
    </>
  );
}

function Assignments({ scope }: PanelProps) {
  const [page, setPage] = useUrlState<number>("partners_assignments_page",1),
    [cyclePage, setCyclePage] = useUrlState<number>("partners_cycles_page",1),
    [bot, setBot] = useUrlState<string>("partners_assignments_bot",""),
    [draft, setDraft] = useState("");
  const suffix = bot ? `&bot_id=${bot}` : "";
  const [rosterPage, setRosterPage] = useState(1),
    [roster, setRoster] = useState<Bot[]>([]);
  const bots = useResource<Page<Bot>>(`/bots?page=${rosterPage}`, scope);
  useEffect(() => {
    if (bots.status === 403) setRoster([]);
    else if (bots.data)
      setRoster((current) =>
        Array.from(
          new Map(
            [...current, ...bots.data!.items].map((item) => [item.id, item]),
          ).values(),
        ),
      );
  }, [bots.data, bots.status]);
  const cycleLabel = (key: string) =>
    key === "activation"
      ? "Подключение"
      : /^\d{4}-\d{2}$/.test(key)
        ? new Intl.DateTimeFormat("ru-RU", {
            month: "long",
            year: "numeric",
            timeZone: "UTC",
          }).format(new Date(`${key}-01T00:00:00Z`))
        : key;
  const a = useResource<Page<Assignment>>(
      `/assignments?page=${page}${suffix}`,
      scope,
    ),
    c = useResource<Page<Cycle>>(`/cycles?page=${cyclePage}${suffix}`, scope);
  return (
    <>
      <h2>Назначения и циклы</h2>
      <form
        noValidate
        className="partners-actions partners-team-filter"
        onSubmit={(e) => {
          e.preventDefault();
          setPage(1);
          setCyclePage(1);
          setBot(draft);
        }}
      >
        <label>
          Бот
          <select value={draft} onChange={(e) => setDraft(e.target.value)}>
            <option value="">Все боты</option>
            {roster.map((item) => (
              <option key={item.id} value={item.id}>
                {item.title}
                {item.username ? ` · @${item.username}` : ""}
              </option>
            ))}
          </select>
        </label>
        {bots.data && roster.length < bots.data.total && (
          <Button
            variant="outline"
            disabled={bots.busy}
            onClick={() => setRosterPage((current) => current + 1)}
          >
            Ещё боты
          </Button>
        )}
        {bots.error && <ErrorNotice error={bots.error} retry={bots.reload} />}
        <Button type="submit" variant="outline">
          Показать
        </Button>
      </form>
      {c.busy ? (
        <Loading />
      ) : c.error ? (
        <ErrorNotice error={c.error} retry={c.reload} />
      ) : (
        c.data && (
          <section className="partners-cycles" aria-label="Циклы распределения">
            {!c.data.items.length ? (
              <Empty>Циклов пока нет.</Empty>
            ) : (
              c.data.items.map((x) => (
                <Card key={x.id}>
                  <div className="partners-section-heading">
                    <b>
                      {x.bot_title ||
                        roster.find((item) => item.id === x.bot_id)?.title ||
                        a.data?.items.find((item) => item.bot_id === x.bot_id)
                          ?.bot_title ||
                        "Название бота недоступно"}{" "}
                      · {cycleLabel(x.cycle_key)}
                    </b>
                    <span>
                      {(
                        {
                          pending: "Ожидает комплекты",
                          complete: "Завершён",
                          skipped: "Пропущен",
                          closed: "Программа завершена",
                        } as Record<string, string>
                      )[x.status] || x.status}
                    </span>
                  </div>
                  {x.status === "skipped" ? (
                    <p>Распределение в этом цикле не выполнялось.</p>
                  ) : (
                    <p>
                      <strong>
                        {x.assigned} из {x.target} комплектов
                      </strong>
                      {x.deficit > 0 &&
                        ` · ${x.status === "pending" ? "Ожидают" : "Не назначено"}: ${x.deficit}`}
                    </p>
                  )}
                </Card>
              ))
            )}
            <Pagination
              page={cyclePage}
              total={c.data.total}
              pageSize={c.data.page_size}
              onChange={setCyclePage}
            />
          </section>
        )
      )}
      {a.busy ? (
        <Loading />
      ) : a.error ? (
        <ErrorNotice error={a.error} retry={a.reload} />
      ) : (
        a.data && (
          <>
            <div className="partners-team-table">
              <table>
                <thead>
                  <tr>
                    <th>Комплект</th>
                    <th>Бот</th>
                    <th>Цикл</th>
                    <th>Назначен</th>
                    <th>Состояние</th>
                  </tr>
                </thead>
                <tbody>
                  {a.data.items.map((x) => (
                    <tr key={x.id}>
                      <th>{x.bundle_title}</th>
                      <td>{x.bot_title}</td>
                      <td>{cycleLabel(x.cycle_key)}</td>
                      <td>{date(x.assigned_at)}</td>
                      <td>
                        {x.revoked_at
                          ? `Отозван ${date(x.revoked_at)}`
                          : "Назначен"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {!a.data.items.length && (
                <Empty>
                  Назначений пока нет. Нехватка комплектов видна в циклах выше.
                </Empty>
              )}
            </div>
            <Pagination
              page={page}
              total={a.data.total}
              pageSize={a.data.page_size}
              onChange={setPage}
            />
          </>
        )
      )}
    </>
  );
}
function Notifications({ scope }: PanelProps) {
  const [page, setPage] = useUrlState<number>("partners_notifications_page",1),[q]=useUrlState<string>("partners_notifications_q",""),[from]=useUrlState<string>("partners_notifications_from",""),[to]=useUrlState<string>("partners_notifications_to","");
  const r = useResource<Page<TeamNotification>>(
    `/notifications?${new URLSearchParams({page:String(page),q,...(from?{date_from:from}:{}),...(to?{date_to:to}:{})})}`,
    scope,
  );
  return (
    <>
      <div className="partners-section-heading">
        <h2>Уведомления</h2>
        <Button variant="outline" onClick={r.reload}>
          Обновить
        </Button>
      </div>
      <RecordFilters key={q+from+to} path="notifications" selection={{q,status:"all",from,to}} />
      {r.busy&&!r.data ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data && (
          <>
            {!r.data.items.length ? (
              <Empty>Уведомлений пока нет.</Empty>
            ) : (
              <div className="partners-team-notifications">
                {r.data.items.map((x) => (
                  <article key={x.id}>
                    <small>{date(x.created_at)}</small>
                    <p>{x.message}</p>
                    <dl>
                      {[
                        ["uses", "Использований"],
                        ["deficit", "Нехватка"],
                        ["recommended_new", "Нужно новых комплектов"],
                      ].map(([key, label]) =>
                        typeof x.details[key] === "number" ? (
                          <div key={key}>
                            <dt>{label}</dt>
                            <dd>{String(x.details[key])}</dd>
                          </div>
                        ) : null,
                      )}
                    </dl>
                  </article>
                ))}
              </div>
            )}
            <Pagination
              page={page}
              total={r.data.total}
              pageSize={r.data.page_size}
              onChange={setPage}
            />
          </>
        )
      )}
    </>
  );
}
function Settings({ scope }: PanelProps) {
  const r = useResource<FinanceSettings>("/settings", scope);
  return (
    <>
      <h2>Расчёты</h2>
      {r.busy&&!r.data ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : r.data ? (
        <Card className="partners-team-form">
          <dl className="partners-settings-summary">
            <div>
              <dt>Минимальная выплата</dt>
              <dd>{usd(r.data.minimum_payout_usd)}</dd>
            </div>
            <div>
              <dt>Среда платежей</dt>
              <dd>{r.data.payment_environment === "live" ? "Реальная" : "Тестовая"}</dd>
            </div>
            <div>
              <dt>Crypto Pay</dt>
              <dd>{r.data.crypto_pay_enabled ? "Включён" : "Выключен"}</dd>
            </div>
          </dl>
        </Card>
      ) : null}
    </>
  );
}
export function TeamPanel({
  panel,
  ...props
}: PanelProps & { panel: TeamPanelName }) {
  const permission = teamPanels.find(([name]) => name === panel)?.[1];
  if (!permission || !allowed(props.access, permission))
    return <Empty>Этот раздел вам недоступен.</Empty>;
  return panel === "Комплекты" ? (
    <Bundles {...props} />
  ) : panel === "Назначения" ? (
    <Assignments {...props} />
  ) : panel === "Уведомления" ? (
    <Notifications {...props} />
  ) : (
    <Settings {...props} />
  );
}
