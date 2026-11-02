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
  TeamIdentity,
  TeamMember,
  TeamNotification,
  usd,
} from "./api";
import {
  ManagementPanel,
  ManagementPanelName,
  managementPanels,
} from "./management";
import {
  Confirm,
  Empty,
  ErrorNotice,
  Loading,
  Pagination,
  useMutation,
  useResource,
} from "./shared";

export const permissions: Array<[string, string]> = [
  ["content.view", "Просмотр комплектов и назначений"],
  ["content.edit", "Создание и редактирование комплектов"],
  ["content.publish", "Публикация комплектов"],
  ["content.archive", "Архивирование комплектов"],
  ["content.delete", "Удаление комплектов"],
  ["pricing.manage", "Цены и расчётный курс Stars"],
  ["bots.manage", "Управление ботами"],
  ["analytics.view", "Просмотр аналитики"],
  ["payouts.manage", "Управление выплатами"],
  ["programs.manage", "Управление программами"],
  ["texts.manage", "Тексты и FAQ"],
  ["access.manage", "Сотрудники и их права"],
];
export type TeamPanelName =
  | "Комплекты"
  | "Назначения"
  | "Уведомления"
  | "Сотрудники"
  | "Расчёты";
export const teamPanels: Array<[TeamPanelName, string]> = [
  ["Комплекты", "content.view"],
  ["Назначения", "content.view"],
  ["Уведомления", "content.view"],
  ["Сотрудники", "access.manage"],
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
  const [page, setPage] = useState(1),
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
  const r = useResource<Page<Content>>(`/catalog?page=${page}`, scope),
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
      {r.busy ? (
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
  const [page, setPage] = useState(1),
    [cyclePage, setCyclePage] = useState(1),
    [bot, setBot] = useState(""),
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
  const [page, setPage] = useState(1);
  const r = useResource<Page<TeamNotification>>(
    `/notifications?page=${page}`,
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
      {r.busy ? (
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
function Members({ scope, onAccessRefresh }: PanelProps) {
  const r = useResource<{ items: TeamMember[] }>("/members", scope),
    m = useMutation(scope);
  const [edit, setEdit] = useState<TeamMember | null>(null),
    [id, setId] = useState(""),
    [reason, setReason] = useState("");
  const open = (row?: TeamMember) => {
    setEdit(
      row
        ? { ...row, permissions: [...row.permissions] }
        : {
            telegram_id: 0,
            sso_username: "",
            permissions: [],
            active: true,
            revision: 0,
            is_super_admin: false,
          },
    );
    setId(row ? String(row.telegram_id) : "");
    setReason("");
    m.clear();
  };
  return (
    <>
      <div className="partners-section-heading">
        <div>
          <h2>Сотрудники</h2>
          <small>
            Только явно назначенные права. SSO-вход сам по себе доступа не даёт.
          </small>
        </div>
        <Button onClick={() => open()}>Добавить сотрудника</Button>
      </div>
      {r.busy ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data && (
          <div className="partners-member-list">
            {r.data.items.map((x) => (
              <Card key={x.telegram_id}>
                <div className="partners-section-heading">
                  <div>
                    <h3>Telegram {x.telegram_id}</h3>
                    <small>
                      {x.sso_username
                        ? `SSO: ${x.sso_username}`
                        : "SSO не привязан"}{" "}
                      · {x.active ? "Доступ включён" : "Доступ выключен"}
                    </small>
                  </div>
                  {x.is_super_admin ? (
                    <b>Защищённый администратор</b>
                  ) : (
                    <Button variant="outline" onClick={() => open(x)}>
                      Изменить права
                    </Button>
                  )}
                </div>
                <p>
                  {x.is_super_admin
                    ? "Все права"
                    : x.permissions
                        .map(
                          (p) =>
                            permissions.find(([key]) => key === p)?.[1] || p,
                        )
                        .join(" · ") || "Права не назначены"}
                </p>
              </Card>
            ))}
          </div>
        )
      )}
      {edit && !edit.is_super_admin && (
        <Confirm
          title={
            edit.revision
              ? "Изменить права сотрудника?"
              : "Добавить сотрудника?"
          }
          busy={m.busy}
          disabled={
            !/^\d+$/.test(id) ||
            !Number.isSafeInteger(Number(id)) ||
            Number(id) <= 0 ||
            !reason.trim()
          }
          onCancel={() => setEdit(null)}
          onConfirm={async () => {
            const result = await m.run(
              `/members/${id}`,
              {
                sso_username: edit.sso_username?.trim() || null,
                permissions: edit.permissions,
                active: edit.active,
                revision: edit.revision,
                reason,
              },
              "PUT",
            );
            if (result) {
              setEdit(null);
              onAccessRefresh ? onAccessRefresh() : r.reload();
            }
          }}
        >
          <div className="partners-team-form">
            <label>
              Telegram ID
              <input
                required
                aria-invalid={
                  id !== "" &&
                  (!Number.isSafeInteger(Number(id)) || Number(id) <= 0)
                }
                inputMode="numeric"
                disabled={edit.revision !== 0}
                value={id}
                onChange={(e) => setId(e.target.value.replace(/\D/g, ""))}
              />
            </label>
            <label>
              Логин SSO, необязательно
              <input
                value={edit.sso_username || ""}
                onChange={(e) =>
                  setEdit({ ...edit, sso_username: e.target.value })
                }
              />
            </label>
            <label className="partners-check">
              <input
                type="checkbox"
                checked={edit.active}
                onChange={(e) => setEdit({ ...edit, active: e.target.checked })}
              />
              Доступ включён
            </label>
            <fieldset className="partners-permissions">
              <legend>Индивидуальные права</legend>
              {permissions.map(([key, label]) => (
                <label className="partners-check" key={key}>
                  <input
                    type="checkbox"
                    checked={edit.permissions.includes(key)}
                    onChange={(e) =>
                      setEdit({
                        ...edit,
                        permissions: e.target.checked
                          ? [...edit.permissions, key]
                          : edit.permissions.filter((p) => p !== key),
                      })
                    }
                  />
                  {label}
                </label>
              ))}
            </fieldset>
            <small>
              Для работы с комплектами нужен просмотр; создание, цены и
              публикация назначаются отдельно.
            </small>
            <label>
              Причина
              <input
                required
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            <ConflictRefresh
              error={m.error}
              reload={() => {
                setEdit(null);
                onAccessRefresh ? onAccessRefresh() : r.reload();
              }}
            />
          </div>
        </Confirm>
      )}
    </>
  );
}
function Settings({ scope, onDirty }: PanelProps) {
  const r = useResource<FinanceSettings>("/settings", scope),
    m = useMutation(scope);
  const [rate, setRate] = useState(""),
    [reason, setReason] = useState("");
  useEffect(() => {
    if (r.data) setRate(r.data.stars_usd_rate || "");
  }, [r.data]);
  const valid = /^\d+(\.\d+)?$/.test(rate) && /[1-9]/.test(rate);
  return (
    <>
      <h2>Расчёты</h2>
      {r.busy ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data && (
          <form
            noValidate
            className="partners-team-form"
            onChange={() => onDirty?.(true)}
            onSubmit={async (e) => {
              e.preventDefault();
              if (!valid || !reason.trim()) return;
              const result = await m.run(
                "/settings",
                { stars_usd_rate: rate, revision: r.data!.revision, reason },
                "PATCH",
              );
              if (result) {
                onDirty?.(false);
                setReason("");
                r.reload();
              }
            }}
          >
            <dl className="partners-settings-summary">
              <div>
                <dt>Минимальная выплата</dt>
                <dd>{usd(r.data.minimum_payout_usd)}</dd>
              </div>
              <div>
                <dt>Среда платежей</dt>
                <dd>
                  {r.data.payment_environment === "live"
                    ? "Реальная"
                    : "Тестовая"}
                </dd>
              </div>
              <div>
                <dt>Telegram Stars</dt>
                <dd>{r.data.stars_enabled ? "Включены" : "Выключены"}</dd>
              </div>
              <div>
                <dt>Crypto Pay</dt>
                <dd>{r.data.crypto_pay_enabled ? "Включён" : "Выключен"}</dd>
              </div>
            </dl>
            <label>
              Нетто USD за 1 Star
              <input
                required
                aria-invalid={rate !== "" && !valid}
                inputMode="decimal"
                value={rate}
                onChange={(e) => setRate(e.target.value.replace(",", "."))}
                placeholder="Курс не настроен"
                aria-describedby="partners-rate-help"
              />
            </label>
            <p id="partners-rate-help">
              Учётная оценка Stars после расходов, не подтверждённые доллары.
              Цена в Stars — базовая цена USD, делённая на курс с округлением
              вверх. Оценка доступна для авансовой выплаты в USDT; ожидание 21
              дня не требуется.
            </p>
            <label>
              Причина
              <input
                required
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            {m.error && (
              <ConflictRefresh
                error={m.error}
                reload={() => {
                  onDirty?.(false);
                  r.reload();
                }}
              />
            )}
            <Button
              type="submit"
              loading={m.busy}
              disabled={!valid || !reason.trim()}
            >
              Сохранить курс
            </Button>
            <p role="status">{m.success}</p>
          </form>
        )
      )}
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
  ) : panel === "Сотрудники" ? (
    <Members {...props} />
  ) : (
    <Settings {...props} />
  );
}
export function TeamWorkspace({
  onLeaveGuard,
}: {
  onLeaveGuard?: (guard: ((go: () => void) => void) | null) => void;
}) {
  type WorkspacePanel = TeamPanelName | ManagementPanelName;
  const identity = useResource<TeamIdentity>("/session"),
    [panel, setPanel] = useState<WorkspacePanel>("Комплекты"),
    [dirty, setDirty] = useState(false),
    [next, setNext] = useState<(() => void) | null>(null),
    [mode, setMode] = useState<"test" | "live" | null>(null);
  const effectiveMode = mode ?? identity.data?.ledger_mode ?? "test";
  const available = identity.data
    ? [...teamPanels, ...managementPanels].filter(([, p]) =>
        allowed(identity.data!, p),
      )
    : [];
  const selected = available.some(([p]) => p === panel)
    ? panel
    : available[0]?.[0];
  const guard = (go: () => void) => (dirty ? setNext(() => go) : go());
  useEffect(() => {
    onLeaveGuard?.(dirty ? guard : null);
    return () => onLeaveGuard?.(null);
  }, [dirty, onLeaveGuard]);
  useEffect(() => {
    if (!dirty) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [dirty]);
  if (identity.busy) return <Loading />;
  if (identity.error)
    return (
      <ErrorNotice
        error={
          identity.status === 403
            ? "Командный доступ не назначен или отозван. Обратитесь к администратору."
            : identity.error
        }
        retry={identity.reload}
      />
    );
  if (!identity.data || !selected)
    return (
      <Empty>
        Доступных разделов нет. Попросите администратора назначить
        индивидуальные права.
      </Empty>
    );
  return (
    <section className="partners-team">
      <div className="partners-section-heading">
        <div>
          <h2>Рабочее пространство</h2>
          <small>Доступ по вашим индивидуальным правам</small>
        </div>
        <div className="partners-actions">
          {["Обзор", "Продажи", "Выплаты"].includes(selected) && (
            <label>
              Учёт
              <select
                value={effectiveMode}
                onChange={(e) => {
                  const value = e.target.value as "test" | "live";
                  guard(() => setMode(value));
                }}
              >
                <option value="test">Тестовый</option>
                <option value="live">Реальный</option>
              </select>
            </label>
          )}
          <Button
            variant="outline"
            onClick={() =>
              guard(() => {
                setDirty(false);
                identity.reload();
              })
            }
          >
            Проверить доступ
          </Button>
        </div>
      </div>
      <nav className="partners-team-nav" aria-label="Разделы команды">
        {available.map(([name]) => (
          <Button
            variant="ghost"
            key={name}
            aria-current={name === selected ? "page" : undefined}
            onClick={() =>
              guard(() => {
                setDirty(false);
                setPanel(name);
              })
            }
          >
            {name}
          </Button>
        ))}
      </nav>
      <div key={selected}>
        {teamPanels.some(([p]) => p === selected) ? (
          <TeamPanel
            panel={selected as TeamPanelName}
            scope="team"
            access={identity.data}
            onDirty={setDirty}
            onAccessRefresh={identity.reload}
          />
        ) : (
          <ManagementPanel
            panel={selected as ManagementPanelName}
            scope="team"
            mode={effectiveMode}
            access={identity.data}
            onDirty={setDirty}
            guard={guard}
          />
        )}
      </div>
      {next && (
        <Confirm
          title="Выйти без сохранения?"
          busy={false}
          onCancel={() => setNext(null)}
          onConfirm={() => {
            const go = next;
            setDirty(false);
            setNext(null);
            go();
          }}
        >
          <p>Несохранённый ввод будет потерян.</p>
        </Confirm>
      )}
    </section>
  );
}
