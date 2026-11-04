import React, { useState } from "react";
import { Button, Card } from "@santi020k/lumen-react";
import { AdminMetricCard, AdminSectionPanel } from "../admin-ui";
import {
  ApiScope,
  Bot,
  FAQ,
  LedgerMode,
  Owner,
  Page,
  Payout,
  Program,
  Sale,
  Summary,
  TeamAccess,
  allowed,
  date,
  statusText,
  usd,
} from "./api";
import { hasHistoricalStars, MoneySource } from "./money";
import {
  Confirm,
  Empty,
  ErrorNotice,
  Loading,
  Pagination,
  StatisticsNotice,
  useMutation,
  useResource,
} from "./shared";
type LeaveGuard = (leave: () => void) => void;
type ManagementProps = {
  scope: ApiScope;
  mode: LedgerMode;
  access: TeamAccess;
  onDirty?: (value: boolean) => void;
  guard?: LeaveGuard;
};
export type ManagementPanelName =
  | "Обзор"
  | "Владельцы"
  | "Боты"
  | "Продажи"
  | "Выплаты"
  | "Программы"
  | "FAQ";
export const managementPanels: Array<[ManagementPanelName, string | string[]]> =
  [
    ["Обзор", "analytics.view"],
    ["Владельцы", "analytics.view"],
    ["Боты", "bots.manage"],
    ["Продажи", "analytics.view"],
    ["Выплаты", ["payouts.manage", "analytics.view"]],
    ["Программы", "programs.manage"],
    ["FAQ", "texts.manage"],
  ];
function Overview({ scope, mode }: ManagementProps) {
  const r = useResource<Summary>(`/summary?mode=${mode}`, scope);
  return r.busy ? (
    <Loading />
  ) : r.error ? (
    <ErrorNotice error={r.error} retry={r.reload} />
  ) : r.data ? (
    <>
      <StatisticsNotice {...r.data} />
      <div className="partners-admin-metrics">
        {[
          [
            r.data.is_test ? "Тестовые продажи" : "Продажи",
            usd(r.data.sales_usd),
          ],
          [
            r.data.is_test ? "Тестовый доход владельцев" : "Доход владельцев",
            usd(r.data.owner_income_usd),
          ],
          ["Доля Gramly", usd(r.data.platform_income_usd)],
        ].map(([label, value]) =>
          scope === true ? (
            <AdminMetricCard
              key={String(label)}
              label={String(label)}
              value={value}
            />
          ) : (
            <Card key={String(label)}>
              <small>{label}</small>
              <strong>{value}</strong>
            </Card>
          ),
        )}
      </div>
      <AdminSectionPanel title="Состояние сервиса">
        <dl className="partners-admin-health">
          {[
            ["Владельцы", r.data.owners_count],
            [
              "Работают ботов",
              `${r.data.active_bots_count} / ${r.data.bots_count}`,
            ],
            ["Заявки на вывод", r.data.pending_payouts],
            ["События в очереди", r.data.queue_depth],
          ].map(([label, value]) => (
            <div key={String(label)}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      </AdminSectionPanel>
      {hasHistoricalStars(r.data.stars_equivalent_usd) && (
        <p>Архивная оценка Stars: {usd(r.data.stars_equivalent_usd)}. Это не подтверждённые доллары.</p>
      )}
      <p className="partners-admin-note">
        {r.data.is_test
          ? "Все денежные показатели этого раздела тестовые и не входят в выручку Hello."
          : "Реальный учёт. Тестовые суммы сюда не входят."}
      </p>
    </>
  ) : null;
}

function Records({
  panel,
  scope,
  mode,
  access,
}: ManagementProps & {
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
  const mutation = useMutation(scope);
  const r = useResource<Page<Owner | Bot | Sale | Payout>>(
    `/${path}?page=${page}&mode=${mode}`,
    scope,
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
                  <Card
                    key={row.id}
                    className={`partners-admin-record partners-admin-record--${path}`}
                  >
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
                        <small>{statusText[row.status] || row.status}</small>
                        <BotActions bot={row} scope={scope} reload={r.reload} />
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
                        <MoneySource value={row} />
                        <dl>
                          <div>
                            <dt>Комиссия</dt>
                            <dd>
                              {row.gateway_fee_usd === null
                                ? "Неизвестна"
                                : usd(row.gateway_fee_usd)}
                            </dd>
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
                          {statusText[row.status] || row.status} ·{" "}
                          {row.is_test
                            ? "Тестовая продажа"
                            : "Реальная продажа"}
                        </small>
                      </>
                    ) : "amount_usd" in row ? (
                      <>
                        <h3>{usd(row.amount_usd)}</h3>
                        <p>
                          {date(row.created_at)} ·{" "}
                          {statusText[row.status] || row.status} ·{" "}
                          {row.is_test ? "Тестовая заявка" : "Реальная заявка"}
                        </p>
                        <MoneySource value={row} />
                        {row.status === "unknown" && (
                          <small>
                            Резерв сохраняется до проверки результата.
                          </small>
                        )}
                        {row.status === "requested" &&
                          allowed(access, "payouts.manage") && (
                            <div className="partners-actions">
                              <Button
                                disabled={
                                  !row.is_test &&
                                  row.recipient_telegram_id == null
                                }
                                onClick={() => {
                                  setPayout(row);
                                  setAction("approve");
                                  setReason("");
                                  mutation.clear();
                                }}
                              >
                                {row.is_test
                                  ? "Завершить тестовую выплату"
                                  : "Одобрить выплату"}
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
              ? payout.is_test
                ? "Завершить тестовую выплату?"
                : "Одобрить выплату?"
              : "Отклонить заявку?"
          }
          busy={mutation.busy}
          disabled={
            !reason.trim() ||
            (action === "approve" &&
              !payout.is_test &&
              payout.recipient_telegram_id == null)
          }
          onCancel={() => setPayout(null)}
          onConfirm={async () => {
            if (
              !reason.trim() ||
              (action === "approve" &&
                !payout.is_test &&
                payout.recipient_telegram_id == null)
            )
              return;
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
            {usd(payout.amount_usd)}.{" "}
            {payout.is_test
              ? "Реального перевода не будет."
              : "Выплата будет исполнена в USDT и подтверждена по данным провайдера."}{" "}
            Действие попадёт в аудит.
          </p>
          <p>
            {payout.recipient_telegram_id == null
              ? "Получатель не указан"
              : `Telegram ID получателя: ${payout.recipient_telegram_id}`}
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
  scope,
}: {
  onDirty: (v: boolean) => void;
  guard: LeaveGuard;
  scope: ApiScope;
}) {
  const r = useResource<{ items: Program[] }>("/programs", scope),
    mutation = useMutation(scope);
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
            {p.is_available ? "Доступна владельцам" : "Скрыта"} · Владельцу{" "}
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
              className="resize-none"
              value={editing.description}
              onChange={(e) =>
                setEditing({ ...editing, description: e.target.value })
              }
            />
          </label>
          <label>
            Инструкция
            <textarea
              className="resize-none"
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
            Доступна владельцам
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
  scope,
}: {
  onDirty: (v: boolean) => void;
  guard: LeaveGuard;
  scope: ApiScope;
}) {
  const r = useResource<{ items: FAQ[] }>("/faq", scope),
    mutation = useMutation(scope);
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
              className="resize-none"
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

function MockSale({ scope }: ManagementProps) {
  const mutation = useMutation(scope),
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

function ProgramSelect({
  scope,
  currentId,
  value,
  onChange,
}: {
  scope: ApiScope;
  currentId: number;
  value: string;
  onChange: (value: string) => void;
}) {
  const r = useResource<{ items: Program[] }>("/programs", scope);
  if (r.busy) return <Loading />;
  if (r.error) return <ErrorNotice error={r.error} retry={r.reload} />;
  const items =
    r.data?.items.filter((p) => p.is_available && p.id !== currentId) || [];
  return items.length ? (
    <label>
      Новая программа
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Выберите программу</option>
        {items.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
    </label>
  ) : (
    <Empty>Других доступных программ пока нет.</Empty>
  );
}
function BotActions({
  bot,
  scope,
  reload,
}: {
  bot: Bot;
  scope: ApiScope;
  reload: () => void;
}) {
  const [action, setAction] = useState(""),
    [program, setProgram] = useState("");
  const m = useMutation(scope);
  return (
    <>
      <div className="partners-actions">
        {!["detached", "detaching"].includes(bot.status) && (
          <>
            <Button
              variant="outline"
              onClick={() => {
                setAction(bot.status === "active" ? "pause" : "resume");
                m.clear();
              }}
            >
              {bot.status === "active" ? "Пауза" : "Возобновить"}
            </Button>
            <Button
              variant="outline"
              onClick={() => {
                setAction("switch");
                setProgram("");
                m.clear();
              }}
            >
              Сменить программу
            </Button>
            <Button
              variant="outline"
              onClick={() => {
                setAction("detach");
                m.clear();
              }}
            >
              Отключить
            </Button>
          </>
        )}
      </div>
      {action && (
        <Confirm
          title={
            action === "pause"
              ? "Поставить бота на паузу?"
              : action === "resume"
                ? "Возобновить бота?"
                : action === "detach"
                  ? "Отключить бота?"
                  : "Сменить программу?"
          }
          busy={m.busy}
          disabled={action === "switch" && !/^\d+$/.test(program)}
          onCancel={() => setAction("")}
          onConfirm={async () => {
            const result = await m.run(`/bots/${bot.id}/actions`, {
              action,
              revision: bot.revision,
              ...(action === "switch" ? { program_id: Number(program) } : {}),
            });
            if (result) {
              setAction("");
              reload();
            }
          }}
        >
          <p>
            {bot.title}. История продаж и начислений сохраняется. Назначения и
            новые продажи зависят от состояния программы.
          </p>
          {action === "switch" && (
            <ProgramSelect
              scope={scope}
              currentId={bot.program_id}
              value={program}
              onChange={setProgram}
            />
          )}
          {m.error && <ErrorNotice error={m.error} />}
        </Confirm>
      )}
    </>
  );
}
export function ManagementPanel({
  panel,
  ...props
}: ManagementProps & { panel: ManagementPanelName }) {
  const permission = managementPanels.find(([name]) => name === panel)?.[1];
  if (!permission || !allowed(props.access, permission))
    return <Empty>Этот раздел вам недоступен.</Empty>;
  const onDirty = props.onDirty || (() => {}),
    guard = props.guard || ((leave: () => void) => leave());
  return panel === "Обзор" ? (
    <Overview {...props} />
  ) : panel === "Программы" ? (
    <Programs scope={props.scope} onDirty={onDirty} guard={guard} />
  ) : panel === "FAQ" ? (
    <FAQEditor scope={props.scope} onDirty={onDirty} guard={guard} />
  ) : (
    <>
      <Records key={`${props.scope}:${panel}:${props.mode}`} {...props} panel={panel} />
      {panel === "Продажи" &&
        props.mode === "test" &&
        props.access.is_super_admin && <MockSale {...props} />}
    </>
  );
}
