import React, { useEffect, useRef, useState } from "react";
import { Button, Card } from "@santi020k/lumen-react";
import { AdminMetricCard, AdminSectionPanel } from "./admin-ui";
import {
  Bot,
  Content,
  Media,
  FAQ,
  Owner,
  Page,
  Payout,
  Program,
  Sale,
  Summary,
  date,
  statusText,
  usd,
} from "./partners/api";
import {
  Confirm,
  Empty,
  ErrorNotice,
  Loading,
  Pagination,
  useMutation,
  useResource,
} from "./partners/shared";
import "./partners/partners.css";
import "./admin-partners.css";

type Panel =
  | "Обзор"
  | "Владельцы"
  | "Боты"
  | "Продажи"
  | "Выплаты"
  | "Программы"
  | "Кружки"
  | "FAQ";
const panels: Panel[] = [
  "Обзор",
  "Владельцы",
  "Боты",
  "Продажи",
  "Выплаты",
  "Программы",
  "Кружки",
  "FAQ",
];
type LeaveGuard = (leave: () => void) => void;

function Overview() {
  const r = useResource<Summary>("/summary", true);
  return r.busy ? (
    <Loading />
  ) : r.error ? (
    <ErrorNotice error={r.error} retry={r.reload} />
  ) : r.data ? (
    <>
      <div className="partners-admin-metrics">
        {[
          ["Тестовые продажи", usd(r.data.sales_usd)],
          ["Тестовый доход владельцев", usd(r.data.owner_income_usd)],
          ["Доля Gramly", usd(r.data.platform_income_usd)],
        ].map(([label, value]) => (
          <AdminMetricCard key={String(label)} label={String(label)} value={value} />
        ))}
      </div>
      <AdminSectionPanel title="Состояние сервиса">
        <dl className="partners-admin-health">
          {[
            ["Владельцы", r.data.owners_count],
            ["Работают ботов", `${r.data.active_bots_count} / ${r.data.bots_count}`],
            ["Заявки на вывод", r.data.pending_payouts],
            ["События в очереди", r.data.queue_depth],
          ].map(([label, value]) => <div key={String(label)}><dt>{label}</dt><dd>{value}</dd></div>)}
        </dl>
      </AdminSectionPanel>
      <p className="partners-admin-note">
        Все денежные показатели этого раздела тестовые и не входят в выручку
        Hello.
      </p>
    </>
  ) : null;
}

function Records({
  panel,
}: {
  panel: "Владельцы" | "Боты" | "Продажи" | "Выплаты";
}) {
  const path = {
    Владельцы: "owners",
    Боты: "bots",
    Продажи: "sales",
    Выплаты: "payouts",
  }[panel];
  const [page, setPage] = useState(1),
    [payout, setPayout] = useState<Payout | null>(null),
    [action, setAction] = useState("approve"),
    [reason, setReason] = useState("");
  const mutation = useMutation(true);
  const r = useResource<Page<Owner | Bot | Sale | Payout>>(
    `/${path}?page=${page}`,
    true,
  );
  return (
    <>
      <div className="partners-section-heading">
        <h2>{panel}</h2>
        <Button variant="outline" onClick={r.reload}>
          Обновить
        </Button>
      </div>
      {r.error && <ErrorNotice error={r.error} retry={r.reload} />}{" "}
      {r.busy ? (
        <Loading />
      ) : (
        r.data && (
          <>
            {!r.data.items.length ? (
              <Empty>Записей пока нет.</Empty>
            ) : (
              <div className="partners-admin-records">
                {r.data.items.map((row) => (
                  <Card key={row.id} className={`partners-admin-record partners-admin-record--${path}`}>
                    {"first_name" in row ? (
                      <>
                        <h3>
                          {row.first_name ||
                            row.username ||
                            `Владелец #${row.id}`}
                        </h3>
                        <p>
                          Telegram ID: {row.telegram_id} · {row.bots_count}{" "}
                          ботов
                        </p>
                      </>
                    ) : "program_name" in row && "username" in row ? (
                      <>
                        <h3>{row.title}</h3>
                        <p>
                          @{row.username} · {row.program_name}
                        </p>
                        <small>
                          Владелец #{row.owner_id} ·{" "}
                          {statusText[row.status] || row.status}
                        </small>
                      </>
                    ) : "gross_usd" in row ? (
                      <>
                        <h3>
                          {row.bot_title} · {usd(row.gross_usd)}
                        </h3>
                        <p>
                          {row.program_name} ·{" "}
                          {row.buyer_username
                            ? `@${row.buyer_username}`
                            : "Без username"}{" "}
                          · {date(row.created_at)}
                        </p>
                        <dl>
                          <div>
                            <dt>Комиссия</dt>
                            <dd>{usd(row.gateway_fee_usd)}</dd>
                          </div>
                          <div>
                            <dt>Владельцу</dt>
                            <dd>{usd(row.owner_income_usd)}</dd>
                          </div>
                          <div>
                            <dt>Gramly</dt>
                            <dd>{usd(row.platform_income_usd)}</dd>
                          </div>
                        </dl>
                        <small>
                          {statusText[row.status] || row.status} · Тестовая
                          продажа
                        </small>
                      </>
                    ) : "amount_usd" in row ? (
                      <>
                        <h3>{usd(row.amount_usd)}</h3>
                        <p>
                          {date(row.created_at)} ·{" "}
                          {statusText[row.status] || row.status} · Тестовая
                          заявка
                        </p>
                        {row.status === "requested" && (
                          <div className="partners-actions">
                            <Button
                              onClick={() => {
                                setPayout(row);
                                setAction("approve");
                                setReason("");
                                mutation.clear();
                              }}
                            >
                              Завершить тестовую выплату
                            </Button>
                            <Button
                              variant="outline"
                              onClick={() => {
                                setPayout(row);
                                setAction("reject");
                                setReason("");
                                mutation.clear();
                              }}
                            >
                              Отклонить
                            </Button>
                          </div>
                        )}
                      </>
                    ) : null}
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
      {payout && (
        <Confirm
          title={
            action === "approve"
              ? "Завершить тестовую выплату?"
              : "Отклонить тестовую заявку?"
          }
          busy={mutation.busy}
          disabled={!reason.trim()}
          onCancel={() => setPayout(null)}
          onConfirm={async () => {
            if (!reason.trim()) return;
            const result = await mutation.run(`/payouts/${payout.id}/actions`, {
              action,
              reason,
            });
            if (result) {
              setPayout(null);
              r.reload();
            }
          }}
        >
          <p>
            {usd(payout.amount_usd)}. Реального перевода не будет. Действие
            попадёт в аудит.
          </p>
          <label htmlFor="partners-payout-reason">
            Причина
            <input
              id="partners-payout-reason"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              aria-invalid={!reason.trim()}
            />
          </label>
          {mutation.error && <ErrorNotice error={mutation.error} />}
        </Confirm>
      )}
    </>
  );
}

function Programs({
  onDirty,
  guard,
}: {
  onDirty: (v: boolean) => void;
  guard: LeaveGuard;
}) {
  const r = useResource<{ items: Program[] }>("/programs", true),
    mutation = useMutation(true);
  const [editing, setEditing] = useState<Program | null>(null),
    [reason, setReason] = useState("");
  if (r.busy) return <Loading />;
  if (r.error) return <ErrorNotice error={r.error} retry={r.reload} />;
  return (
    <>
      {r.data?.items.map((p) => (
        <Card className="partners-admin-program" key={p.id}>
          <h3>{p.name}</h3>
          <p>{p.description}</p>
          <small>
            {p.category.name} ·{" "}
            {p.is_available ? "Доступна в пилоте" : "Скрыта"} · Владельцу{" "}
            {(p.owner_share_bps ?? 7500) / 100}% после комиссии
          </small>
          <Button
            variant="outline"
            onClick={() =>
              guard(() => {
                onDirty(false);
                setEditing({ ...p });
                setReason("");
                mutation.clear();
              })
            }
          >
            Редактировать
          </Button>
        </Card>
      ))}
      {editing && (
        <form
          noValidate
          className="partners-admin-form"
          onChange={() => onDirty(true)}
          onSubmit={async (e) => {
            e.preventDefault();
            if (!editing.name.trim() || !reason.trim()) return;
            const result = await mutation.run(
              `/programs/${editing.id}`,
              {
                name: editing.name,
                description: editing.description,
                instructions: editing.instructions || "",
                is_available: editing.is_available,
                owner_share_bps: editing.owner_share_bps ?? 7500,
                revision: editing.revision,
                reason,
              },
              "PATCH",
            );
            if (result) {
              setEditing(null);
              onDirty(false);
              r.reload();
            }
          }}
        >
          <h2>Настройки программы</h2>
          <label>
            Название
            <input
              value={editing.name}
              onChange={(e) => setEditing({ ...editing, name: e.target.value })}
            />
          </label>
          <label>
            Описание
            <textarea
              value={editing.description}
              onChange={(e) =>
                setEditing({ ...editing, description: e.target.value })
              }
            />
          </label>
          <label>
            Инструкция
            <textarea
              value={editing.instructions || ""}
              onChange={(e) =>
                setEditing({ ...editing, instructions: e.target.value })
              }
            />
          </label>
          <label>
            Доля владельца, базисные пункты
            <input
              type="number"
              min="0"
              max="10000"
              value={editing.owner_share_bps ?? 7500}
              onChange={(e) =>
                setEditing({
                  ...editing,
                  owner_share_bps: Number(e.target.value),
                })
              }
            />
            <small>
              7500 = 75%. Для новых продаж, сохранённые суммы не меняются.
            </small>
          </label>
          <label className="partners-checkbox">
            <input
              type="checkbox"
              checked={editing.is_available}
              onChange={(e) =>
                setEditing({ ...editing, is_available: e.target.checked })
              }
            />
            Доступна в закрытом пилоте
          </label>
          <label>
            Причина изменения
            <input value={reason} onChange={(e) => setReason(e.target.value)} />
          </label>
          {mutation.error && (
            <ErrorNotice
              error={mutation.error}
              retry={() => {
                setEditing(null);
                onDirty(false);
                r.reload();
              }}
            />
          )}
          <Button
            type="submit"
            loading={mutation.busy}
            disabled={!editing.name.trim() || !reason.trim()}
          >
            Сохранить программу
          </Button>
        </form>
      )}
    </>
  );
}

function FAQEditor({
  onDirty,
  guard,
}: {
  onDirty: (v: boolean) => void;
  guard: LeaveGuard;
}) {
  const r = useResource<{ items: FAQ[] }>("/faq", true),
    mutation = useMutation(true);
  const [editing, setEditing] = useState<FAQ | null>(null),
    [reason, setReason] = useState("");
  return (
    <>
      <Button
        onClick={() =>
          guard(() => {
            onDirty(false);
            setEditing({ id: 0, question: "", answer: "", revision: 0 });
            setReason("");
            mutation.clear();
          })
        }
      >
        Добавить вопрос
      </Button>
      {r.busy ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data?.items.map((f) => (
          <Card className="partners-admin-program" key={f.id}>
            <h3>{f.question}</h3>
            <p>{f.answer}</p>
            <Button
              variant="outline"
              onClick={() =>
                guard(() => {
                  onDirty(false);
                  setEditing({ ...f });
                  setReason("");
                  mutation.clear();
                })
              }
            >
              Редактировать
            </Button>
          </Card>
        ))
      )}
      {editing && (
        <form
          noValidate
          className="partners-admin-form"
          onChange={() => onDirty(true)}
          onSubmit={async (e) => {
            e.preventDefault();
            if (
              !editing.question.trim() ||
              !editing.answer.trim() ||
              (editing.id && !reason.trim())
            )
              return;
            const result = await mutation.run(
              `/faq${editing.id ? `/${editing.id}` : ""}`,
              editing.id
                ? {
                    question: editing.question,
                    answer: editing.answer,
                    revision: editing.revision,
                    reason,
                  }
                : { question: editing.question, answer: editing.answer },
              editing.id ? "PATCH" : "POST",
            );
            if (result) {
              setEditing(null);
              onDirty(false);
              r.reload();
            }
          }}
        >
          <h2>{editing.id ? "Редактирование" : "Новый вопрос"}</h2>
          <label>
            Вопрос
            <input
              value={editing.question}
              onChange={(e) =>
                setEditing({ ...editing, question: e.target.value })
              }
            />
          </label>
          <label>
            Ответ
            <textarea
              value={editing.answer}
              onChange={(e) =>
                setEditing({ ...editing, answer: e.target.value })
              }
            />
          </label>
          {!!editing.id && (
            <label>
              Причина
              <input
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
          )}
          {mutation.error && <ErrorNotice error={mutation.error} />}
          <Button
            type="submit"
            loading={mutation.busy}
            disabled={
              !editing.question.trim() ||
              !editing.answer.trim() ||
              (!!editing.id && !reason.trim())
            }
          >
            Сохранить FAQ
          </Button>
        </form>
      )}
    </>
  );
}

function Catalog({ onDirty }: { onDirty: (v: boolean) => void }) {
  const fileInput = useRef<HTMLInputElement>(null);
  const [page, setPage] = useState(1),
    [title, setTitle] = useState(""),
    [order, setOrder] = useState("0"),
    [file, setFile] = useState<File | null>(null),
    [uploaded, setUploaded] = useState<Media | null>(null),
    [validation, setValidation] = useState(""),
    [editing, setEditing] = useState<Content | null>(null),
    [reason, setReason] = useState("");
  const r = useResource<Page<Content>>(`/catalog?page=${page}`, true),
    mutation = useMutation(true),
    upload = useMutation(true);
  const uploadFile = async () => {
    if (!file) return;
    setValidation("");
    if (file.size > 20 * 1024 * 1024) {
      setValidation("Файл больше 20 МиБ. Выберите меньший MP4.");
      return;
    }
    if (!file.name.toLowerCase().endsWith(".mp4")) {
      setValidation(
        "Выберите MP4. Фактический формат дополнительно проверит сервер.",
      );
      return;
    }
    const form = new FormData();
    form.set("file", file);
    const result = await upload.run<Media>("/media", form);
    if (result) setUploaded(result);
  };
  return (
    <>
      <div className="partners-section-heading">
        <h2>Общий каталог кружков</h2>
        <Button variant="outline" onClick={r.reload}>
          Обновить
        </Button>
      </div>
      <p>
        Контент общий для программы. Продажи и доступ каждого бота независимы.
        Выдача покупателям пока не включена.
      </p>
      <form
        noValidate
        className="partners-admin-form"
        onChange={() => onDirty(true)}
        onSubmit={async (e) => {
          e.preventDefault();
          if (!uploaded || !title.trim()) return;
          const result = await mutation.run("/catalog", {
            title,
            media_id: uploaded.id,
            sort_order: Number(order),
          });
          if (result) {
            setTitle("");
            setUploaded(null);
            setFile(null);
            if (fileInput.current) fileInput.current.value = "";
            onDirty(false);
            r.reload();
          }
        }}
      >
        <h3>Новый кружок</h3>
        <label>
          Название
          <input value={title} onChange={(e) => setTitle(e.target.value)} />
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
          Файл MP4 до 20 МиБ
          <input
            type="file"
            ref={fileInput}
            accept="video/mp4,.mp4"
            disabled={upload.busy}
            onChange={(e) => {
              setFile(e.target.files?.[0] || null);
              setUploaded(null);
              setValidation("");
            }}
          />
        </label>
        <Button
          variant="outline"
          disabled={!file || upload.busy || mutation.busy}
          loading={upload.busy}
          onClick={() => void uploadFile()}
        >
          Загрузить файл
        </Button>
        {validation && <ErrorNotice error={validation} />}{" "}
        {upload.error && <ErrorNotice error={upload.error} />}{" "}
        {uploaded && (
          <>
            <p role="status">Файл загружен. Сохраните черновик.</p>
            <video
              controls
              preload="metadata"
              src={uploaded.preview_url}
              aria-label="Предпросмотр нового кружка"
            />
          </>
        )}
        {mutation.error && <ErrorNotice error={mutation.error} />}
        <Button
          type="submit"
          disabled={!uploaded || !title.trim() || upload.busy}
          loading={mutation.busy}
        >
          Сохранить черновик
        </Button>
      </form>
      {r.busy ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : (
        r.data && (
          <>
            {!r.data.items.length ? (
              <Empty>Добавьте первый файл и сохраните черновик.</Empty>
            ) : (
              <div className="partners-admin-catalog">
                {r.data.items.map((c) => (
                  <Card key={c.id}>
                    <video
                      controls
                      preload="none"
                      src={c.preview_url}
                      aria-label={`Предпросмотр: ${c.title}`}
                    />
                    <h3>{c.title}</h3>
                    <p>
                      {statusText[c.state]} · порядок {c.sort_order}
                    </p>
                    <Button
                      variant="outline"
                      onClick={() => {
                        setEditing({ ...c });
                        setReason("");
                        mutation.clear();
                      }}
                    >
                      Изменить
                    </Button>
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
      {editing && (
        <Confirm
          title="Изменить материал"
          busy={mutation.busy}
          disabled={!editing.title.trim() || !reason.trim()}
          onCancel={() => setEditing(null)}
          onConfirm={async () => {
            if (!editing.title.trim() || !reason.trim()) return;
            const result = await mutation.run(
              `/catalog/${editing.id}`,
              {
                title: editing.title,
                state: editing.state,
                sort_order: editing.sort_order,
                revision: editing.revision,
                reason,
              },
              "PATCH",
            );
            if (result) {
              setEditing(null);
              r.reload();
            }
          }}
        >
          <div className="partners-admin-form">
            <label>
              Название
              <input
                value={editing.title}
                onChange={(e) =>
                  setEditing({ ...editing, title: e.target.value })
                }
              />
            </label>
            <label>
              Статус
              <select
                value={editing.state}
                onChange={(e) =>
                  setEditing({ ...editing, state: e.target.value })
                }
              >
                <option value="draft">Черновик</option>
                <option value="published">Опубликовано</option>
                <option value="archived">В архиве</option>
              </select>
            </label>
            <label>
              Порядок
              <input
                type="number"
                value={editing.sort_order}
                onChange={(e) =>
                  setEditing({ ...editing, sort_order: Number(e.target.value) })
                }
              />
            </label>
            <label>
              Причина
              <input
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            {mutation.error && <ErrorNotice error={mutation.error} />}
          </div>
        </Confirm>
      )}
    </>
  );
}

function MockSale() {
  const mutation = useMutation(true),
    [form, setForm] = useState({
      bot_id: "",
      buyer_telegram_id: "",
      gross_usd: "",
      gateway_fee_usd: "0.00",
    });
  return (
    <details className="partners-faq">
      <summary>Создать тестовую продажу</summary>
      <form
        noValidate
        className="partners-admin-form"
        onSubmit={async (e) => {
          e.preventDefault();
          if (
            !Number(form.bot_id) ||
            !Number(form.buyer_telegram_id) ||
            !/^\d+(\.\d{1,2})?$/.test(form.gross_usd) ||
            !/^\d+(\.\d{1,2})?$/.test(form.gateway_fee_usd)
          )
            return;
          await mutation.run("/mock/sales", {
            ...form,
            bot_id: Number(form.bot_id),
            buyer_telegram_id: Number(form.buyer_telegram_id),
          });
        }}
      >
        <p>
          Синтетические запуск и оплата. Не подтверждает реальный платёж и не
          создаёт реального заработка.
        </p>
        {Object.entries({
          bot_id: "ID подключённого бота",
          buyer_telegram_id: "Telegram ID тестового покупателя",
          gross_usd: "Сумма покупки, USD",
          gateway_fee_usd: "Комиссия, USD",
        }).map(([key, label]) => (
          <label key={key}>
            {label}
            <input
              inputMode="decimal"
              value={form[key as keyof typeof form]}
              onChange={(e) => setForm({ ...form, [key]: e.target.value })}
            />
          </label>
        ))}
        {mutation.error && <ErrorNotice error={mutation.error} />}
        <p role="status">{mutation.success}</p>
        <Button type="submit" loading={mutation.busy}>
          Создать тестовую продажу
        </Button>
      </form>
    </details>
  );
}

export default function AdminPartners({
  onLeaveGuard,
}: {
  onLeaveGuard?: (guard: LeaveGuard | null) => void;
}) {
  const [panel, setPanel] = useState<Panel>("Обзор"),
    [dirty, setDirty] = useState(false),
    [leave, setLeave] = useState<(() => void) | null>(null);
  const guard: LeaveGuard = (go) => {
    if (dirty) setLeave(() => go);
    else go();
  };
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
  return (
    <section className="partners-admin" data-product="partners">
      <nav className="partners-admin-nav" aria-label="Разделы GramlyPartners">
        {panels.map((p) => (
          <Button
            key={p}
            variant="ghost"
            aria-current={panel === p ? "page" : undefined}
            onClick={() =>
              guard(() => {
                setDirty(false);
                setPanel(p);
              })
            }
          >
            {p}
          </Button>
        ))}
      </nav>
      <div key={panel}>
        {panel === "Обзор" ? (
          <Overview />
        ) : panel === "Программы" ? (
          <Programs onDirty={setDirty} guard={guard} />
        ) : panel === "FAQ" ? (
          <FAQEditor onDirty={setDirty} guard={guard} />
        ) : panel === "Кружки" ? (
          <Catalog onDirty={setDirty} />
        ) : (
          <>
            <Records panel={panel} />
            {panel === "Продажи" && <MockSale />}
          </>
        )}
      </div>
      {leave && (
        <Confirm
          title="Выйти без сохранения?"
          busy={false}
          onCancel={() => setLeave(null)}
          onConfirm={() => {
            setDirty(false);
            setLeave(null);
            leave();
          }}
        >
          <p>
            Несохранённые изменения останутся только в текущем редакторе и будут
            потеряны при переходе.
          </p>
        </Confirm>
      )}
    </section>
  );
}
