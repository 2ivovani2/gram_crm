import React, { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { Button, Card } from "@santi020k/lumen-react";
import "@santi020k/lumen-react/styles/critical.css";
import { loadTelegramSdk } from "../telegram-sdk";
import {useUrlState,updateUrl} from "../url-state";
import {
  Bot,
  LedgerMode,
  decimalAtLeast,
  Dashboard,
  FAQ,
  Page,
  Payout,
  Program,
  Sale,
  Session,
  date,
  mutationKey,
  partnersApi,
  PartnersError,
  statusText,
  usd,
} from "./api";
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
import {hasHistoricalStars, MoneySource} from "./money";
import "./partners.css";


type Screen =
  | "Главная"
  | "Статистика"
  | "Мои боты"
  | "Продажи"
  | "Выплаты"
  | "FAQ"
  | "Ещё";
const screens: Screen[] = [
  "Главная",
  "Статистика",
  "Мои боты",
  "Продажи",
  "Выплаты",
  "FAQ",
];
const params = (values: Record<string, string>) =>
  new URLSearchParams(Object.entries(values).filter(([, v]) => v)).toString();
const iconPaths: Record<string, string> = {
  Фильтр: "M4 7h16M7 12h10M10 17h4",
  Главная: "M3 11 12 3l9 8M5 10v11h14V10M9 21v-7h6v7",
  Статистика: "M4 21V12M11 21V4M18 21V8",
  "Мои боты": "M4 7h16v13H4zM12 3v4M8 12h1M15 12h1M8 16h8",
  Продажи: "M3 4h3l3 12h10l2-9H7M10 21h.1M18 21h.1",
  Выплаты: "M3 7h18v13H3zM3 7l13-4v4M16 12h5",
  FAQ: "M9 8a3 3 0 1 1 5 2l-2 2v2M12 18h.01",
  Ещё: "M4 12h.01M12 12h.01M20 12h.01",
};
function Icon({ name }: { name: string }) {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d={iconPaths[name] || iconPaths.Главная} />
    </svg>
  );
}
function Logo() {
  return (
    <span className="partners-logo">
      <b>G/</b>
      <span>
        Gramly<strong>Partners</strong>
      </span>
    </span>
  );
}

function Chart({ data }: { data: Dashboard }) {
  const [metric, setMetric] = useState<"sales" | "income" | "conversion">(
    "sales",
  );
  const values = data.series.map((p) => {
    const value = metric === "sales"
        ? p.sales_usd
        : metric === "income"
          ? p.owner_income_usd
          : p.conversion_percent;
    return value === null ? null : Number(value);
  });
  const measured = values.filter((v): v is number => v !== null);
  const max = Math.max(1, ...measured);
  let connected = false;
  const points = values
    .map((v, i) => {
      if (v === null) {
        connected = false;
        return "";
      }
      const command = connected ? "L" : "M";
      connected = true;
      return `${command}${20 + (i * 360) / Math.max(1, values.length - 1)},${180 - (v / max) * 140}`;
    })
    .join(" ");
  return (
    <Card className="partners-chart">
      <div className="partners-section-heading">
        <h2>Динамика</h2>
        <div className="partners-segment" aria-label="Показатель графика">
          {(
            [
              ["sales", "Продажи"],
              ["income", "Доход"],
              ["conversion", "Конверсия"],
            ] as const
          ).map(([key, label]) => (
            <Button
              key={key}
              variant={metric === key ? "default" : "ghost"}
              aria-pressed={metric === key}
              onClick={() => setMetric(key)}
            >
              {label}
            </Button>
          ))}
        </div>
      </div>
      {!data.series.length ? (
        <Empty>За этот период ещё нет точек графика.</Empty>
      ) : (
        <>
          {!measured.length ? (
            <Empty>Нет данных о конверсии за выбранный период.</Empty>
          ) : <svg
            viewBox="0 0 400 220"
            className={`partners-line-chart ${metric === "income" ? "income" : ""}`}
            role="img"
            aria-label={`${metric === "sales" ? "Сумма продаж" : metric === "income" ? "Доход владельца" : "Конверсия"}, ${measured.length} точек. Точные значения в таблице ниже.`}
          >
            <path className="grid" d="M20 40H380M20 110H380M20 180H380" />
            <path className="series" d={points} />
            {values.map((v, i) => v === null ? null : (
              <circle
                key={i}
                cx={20 + (i * 360) / Math.max(1, values.length - 1)}
                cy={180 - (v / max) * 140}
                r="4"
              />
            ))}
            <text x="20" y="208">
              {data.series[0]?.date}
            </text>
            <text x="380" y="208" textAnchor="end">
              {data.series.at(-1)?.date}
            </text>
          </svg>}
          <details className="partners-chart-values">
            <summary>Точные значения графика</summary>
            <div className="partners-table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>Дата</th>
                    <th>Продажи</th>
                    <th>Доход</th>
                    <th>Конверсия</th>
                  </tr>
                </thead>
                <tbody>
                  {data.series.map((p) => (
                    <tr key={p.date}>
                      <th>{p.date}</th>
                      <td>{usd(p.sales_usd)}</td>
                      <td>{usd(p.owner_income_usd)}</td>
                      <td>
                        {p.conversion_percent === null
                          ? "Нет данных"
                          : `${p.conversion_percent}%`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </>
      )}
    </Card>
  );
}

function Stats({
  query, home, filters, onPayout, onPeriod,
}: {
  query: string;
  home: boolean;
  filters: React.ReactNode;
  onPayout: () => void;
  onPeriod: (period: Dashboard["period"]) => void;
}) {
  const { data, busy, error, reload } = useResource<Dashboard>(`/dashboard?${query}`);
  useEffect(() => { if (data) onPeriod(data.period); }, [data, onPeriod]);
  return <>
    <div className={`partners-overview ${home ? "with-balance" : ""}`}>
      {home && <div className="partners-account">{data && <>
        <Card className="partners-balance">
          <div className="partners-balance-heading"><h2>{data.is_test?"Тестовый баланс":"Доступный баланс"}</h2><span>USD</span></div>
          <strong>{usd(data.balance.available_usd)}</strong>
          <p>В резерве <b>{usd(data.balance.reserved_usd)}</b></p>
          {data.stale && <small>Баланс рассчитан при загрузке.</small>}
          {hasHistoricalStars(data.balance.stars_equivalent_usd)&&<small>Архивная оценка Stars: {usd(data.balance.stars_equivalent_usd)}. Это не подтверждённые доллары.</small>}
          <Button onClick={onPayout}>{data.is_test?"Тестовый вывод":"Запросить вывод"} <Icon name="Выплаты" /></Button>
          <small>{data.is_test?"Реальных переводов нет":"Минимальная заявка — 10 USD. Выплата в USDT."}</small>
        </Card>
        <section className="partners-today" aria-label="Показатели за сегодня">
          <h2>Сегодня</h2>
          <dl><div><dt>Продажи</dt><dd>{data.today.sales_count}</dd></div><div><dt>Сумма</dt><dd>{usd(data.today.sales_usd)}</dd></div><div><dt>Ваш доход</dt><dd>{usd(data.today.owner_income_usd)}</dd></div></dl>
        </section>
        <p className="partners-account-terms">75% после комиссии шлюза — владельцу.</p>
      </>}</div>}
      <section className="partners-performance" aria-label="Результаты за период">
        {filters}
        {busy ? <Loading /> : error ? <ErrorNotice error={error} retry={reload} /> : data ? <>
        <StatisticsNotice {...data} />
        <Chart data={data} />
        <dl className="partners-kpis period">
          <div><dt>Продажи</dt><dd><strong>{data.totals.sales_count}</strong></dd></div>
          <div><dt>Сумма продаж</dt><dd><strong>{usd(data.totals.sales_usd)}</strong></dd></div>
          <div><dt>Ваш доход</dt><dd><strong>{usd(data.totals.owner_income_usd)}</strong></dd></div>
          <div><dt>Конверсия</dt><dd><strong>{data.totals.conversion_percent === null ? "Нет данных" : `${data.totals.conversion_percent}%`}</strong><small>{data.totals.buyers} покупателей / {data.totals.started_users} запусков</small></dd></div>
        </dl>
        {hasHistoricalStars(data.totals.stars_equivalent_usd)&&<p className="partners-footnote">Архивная оценка Stars за период: {usd(data.totals.stars_equivalent_usd)}. Это не подтверждённые доллары.</p>}
        <p className="partners-footnote">{data.period.date_from} — {data.period.date_to} · Москва · {data.bots_count} ботов</p>
        </> : null}
      </section>
    </div>
  </>;
}

type ReportSelection = { botId: string; from: string; to: string; group: string };
function ReportFilter({ selection, bots, onApply, withGrouping }: {
  selection: ReportSelection;
  bots: Bot[];
  onApply: (next: ReportSelection) => void;
  withGrouping: boolean;
}) {
  const [open, setOpen] = useState(false), [draft, setDraft] = useState(selection);
  const periodDate = (value: string) => value ? new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(`${value}T00:00:00Z`)) : "";
  const period = selection.from && selection.to ? `${periodDate(selection.from)} — ${periodDate(selection.to)}` : selection.from ? `С ${periodDate(selection.from)}` : selection.to ? `По ${periodDate(selection.to)}` : "Текущий месяц";
  const invalid = Boolean(draft.from && draft.to && draft.from > draft.to);
  return <>
    <Button className="partners-filter-trigger" variant="outline" aria-label="Изменить период и бота" aria-describedby="partners-filter-summary" aria-haspopup="dialog" aria-expanded={open} onClick={() => { setDraft(selection); setOpen(true); }}>
      <span id="partners-filter-summary"><b>{bots.find(b => String(b.id) === selection.botId)?.title || "Все боты"}</b><small>{period}</small></span><Icon name="Фильтр" />
    </Button>
    {open && <Confirm title="Период и бот" busy={false} confirmLabel="Применить" disabled={invalid} onCancel={() => setOpen(false)} onConfirm={() => { onApply(draft); setOpen(false); }}>
      <div className="partners-filter-fields">
        <label>Бот<select value={draft.botId} onChange={e => setDraft({ ...draft, botId: e.target.value })}><option value="">Все боты</option>{bots.map(b => <option value={b.id} key={b.id}>{b.title}</option>)}</select></label>
        <div className="partners-date-pair"><label>С даты<input type="date" value={draft.from} onChange={e => setDraft({ ...draft, from: e.target.value })}/></label><label>По дату<input type="date" value={draft.to} min={draft.from} onChange={e => setDraft({ ...draft, to: e.target.value })}/></label></div>
        {withGrouping && <label>Группировка<select value={draft.group} onChange={e => setDraft({ ...draft, group: e.target.value })}><option value="day">День</option><option value="week">Неделя</option><option value="month">Месяц</option><option value="quarter">Три месяца</option></select></label>}
        {invalid ? <p role="alert">Дата окончания должна быть не раньше даты начала.</p> : <small>Время отчётов — московское. Пустые даты — текущий месяц.</small>}
      </div>
    </Confirm>}
  </>;
}

function Bots({
  bots,
  reload,
  onStats,
}: {
  bots: Bot[];
  reload: () => void;
  onStats: (id: number) => void;
}) {
  const [selected, setSelected] = useState<Bot | null>(null),
    [action, setAction] = useState(""),
    [program, setProgram] = useState("");
  const programs = useResource<{ items: Program[] }>("/programs");
  const mutation = useMutation();
  const commit = async () => {
    if (!selected) return;
    const result = await mutation.run(`/bots/${selected.id}/actions`, {
      action,
      revision: selected.revision,
      ...(action === "switch" ? { program_id: Number(program) } : {}),
    });
    if (result) {
      setSelected(null);
      reload();
    }
  };
  return (
    <>
      {!bots.length ? (
        <Empty>
          Подключите нового бота через «Выбрать ПП» в боте GramlyPartners.
          Токен вводится только там.
        </Empty>
      ) : (
        <div className="partners-bot-list">
          {bots.map((bot) => (
            <Card key={bot.id}>
              <div className="partners-section-heading">
                <div>
                  <h2>{bot.title}</h2>
                  <p>
                    @{bot.username} · {bot.program_name}
                  </p>
                </div>
                <span className={`partners-status ${bot.status}`}>
                  {statusText[bot.status] || bot.status}
                </span>
              </div>
              {bot.assigned_bundles!==undefined&&<p className="partners-allocation">Доступно комплектов: <b>{bot.assigned_bundles}</b>{bot.pending_bundles?` · Ожидают: ${bot.pending_bundles}`:""}{bot.next_cycle_at&&<small>Следующий цикл: {date(bot.next_cycle_at)}</small>}{bot.assigned_bundles===0&&<small>Пока комплектов нет, продажи недоступны. Бот не получает видео автоматически.</small>}</p>}
              {bot.last_error_code && (
                <p>
                  Боту нужно внимание. Откройте бота GramlyPartners, чтобы проверить
                  подключение.
                </p>
              )}
              <div className="partners-actions">
                <Button variant="outline" onClick={() => onStats(bot.id)}>
                  Статистика
                </Button>
                {!["detached", "detaching", "connecting"].includes(
                  bot.status,
                ) && (
                  <>
                    <Button
                      onClick={() => {
                        mutation.clear();
                        setSelected(bot);
                        setAction(bot.status === "paused" ? "resume" : "pause");
                      }}
                    >
                      {bot.status === "paused" ? "Возобновить" : "Пауза"}
                    </Button>
                    <Button
                      variant="outline"
                      onClick={() => {
                        mutation.clear();
                        setSelected(bot);
                        setAction("switch");
                        setProgram("");
                      }}
                    >
                      Сменить ПП
                    </Button>
                  </>
                )}
                {!["detached", "detaching"].includes(bot.status) && (
                  <Button
                    variant="ghost"
                    onClick={() => {
                      mutation.clear();
                      setSelected(bot);
                      setAction("detach");
                    }}
                  >
                    Отключить
                  </Button>
                )}
              </div>
            </Card>
          ))}
        </div>
      )}
      {selected && (
        <Confirm
          title={
            action === "detach"
              ? "Отключить бота?"
              : action === "switch"
                ? "Сменить программу?"
                : action === "pause"
                  ? "Поставить на паузу?"
                  : "Возобновить работу?"
          }
          busy={mutation.busy}
          disabled={action === "switch" && !program}
          onCancel={() => setSelected(null)}
          onConfirm={() => void commit()}
        >
          <p>
            {selected.title}.{" "}
            {action === "detach"
              ? "Бот отключится от GramlyPartners. Сценарии остановятся, история продаж и начислений сохранится."
              : action === "pause"
                ? "Новые сценарии остановятся. История и начисления сохранятся."
                : "История прежней программы сохранится."}
          </p>
          {action === "switch" && (
            <label>
              Новая программа
              <select
                value={program}
                onChange={(e) => setProgram(e.target.value)}
              >
                <option value="">Выберите программу</option>
                {programs.data?.items
                  .filter((p) => p.id !== selected.program_id)
                  .map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
              </select>
              {!programs.data?.items.some(
                (p) => p.id !== selected.program_id,
              ) && <small>Других доступных программ пока нет.</small>}
            </label>
          )}
          {mutation.error && (
            <>
              <ErrorNotice error={mutation.error} />
              <Button
                variant="outline"
                onClick={() => {
                  setSelected(null);
                  reload();
                }}
              >
                Загрузить актуальные данные
              </Button>
            </>
          )}
        </Confirm>
      )}
    </>
  );
}

export function Sales({
  query = "",
  admin = false,
}: {
  query?: string;
  admin?: boolean;
}) {
  const [page, setPage] = useState(1);
  useEffect(() => setPage(1), [query]);
  const r = useResource<Page<Sale>>(`/sales?${query}&page=${page}`, admin);
  return (
    <>
      <div className="partners-section-heading">
        <h2>История продаж</h2>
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
              <Empty>
                Подтверждённых тестовых продаж за выбранный период нет.
              </Empty>
            ) : (
              <div className="partners-sales">
                {r.data.items.map((s) => (
                  <Card key={s.id}>
                    <div className="partners-section-heading">
                      <div>
                        <h3>{s.bot_title}</h3>
                        <small>
                          {date(s.created_at)} · {s.program_name}
                        </small>
                      </div>
                      <span>{statusText[s.status] || s.status}</span>
                    </div>
                    <p>
                      {s.buyer_username
                        ? `@${s.buyer_username}`
                        : "Покупатель без username"}{" "}
                      · {s.is_test?"Тестовая продажа":"Реальная продажа"}
                    </p>
                    <MoneySource value={s}/>
                    <dl>
                      <div>
                        <dt>Покупка</dt>
                        <dd>{usd(s.gross_usd)}</dd>
                      </div>
                      <div>
                        <dt>Комиссия</dt>
                        <dd>{s.gateway_fee_usd===null?"Неизвестна":usd(s.gateway_fee_usd)}</dd>
                      </div>
                      <div>
                        <dt>Владельцу</dt>
                        <dd>{usd(s.owner_income_usd)}</dd>
                      </div>
                      <div>
                        <dt>Gramly</dt>
                        <dd>{usd(s.platform_income_usd)}</dd>
                      </div>
                    </dl>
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
    </>
  );
}

function Payouts({mode}:{mode:LedgerMode}) {
  const [page, setPage] = useState(1),
    [amount, setAmount] = useState("");
  const mutation = useMutation();
  const r = useResource<Page<Payout>>(`/payouts?page=${page}&mode=${mode}`);
  const minimum=mode==="live"?1000:1;
  return (
    <>
      <Card>
        <h2>{mode==="test"?"Тестовая заявка на вывод":"Заявка на вывод"}</h2>
        <p>
          {mode==="test"?"Проверка баланса и статусов. Реальные деньги не переводятся.":"Минимум 10 USD. Выплата в USDT после проверки заявки; фактический курс сохраняется провайдером."}
        </p>
        <form
          noValidate
          onSubmit={async (e) => {
            e.preventDefault();
            if (!decimalAtLeast(amount,minimum))
              return;
            const result = await mutation.run(`/payouts?mode=${mode}`, {
              amount_usd: amount,
            });
            if (result) {
              setAmount("");
              r.reload();
            }
          }}
        >
          <label htmlFor="payout-amount">Сумма, USD</label>
          <div className="partners-actions">
            <input
              id="payout-amount"
              inputMode="decimal"
              value={amount}
              onChange={(e) => setAmount(e.target.value.replace(",", "."))}
              placeholder="0.00"
              aria-describedby="payout-help"
              aria-invalid={amount!==""&&!decimalAtLeast(amount,minimum)}
              required
            />
            <Button
              type="submit"
              loading={mutation.busy}
              disabled={
                !decimalAtLeast(amount,minimum)
              }
            >
              {mode==="test"?"Создать тестовую заявку":"Создать заявку на вывод"}
            </Button>
          </div>
          <small id="payout-help">
            Не более двух знаков после точки и доступного баланса. {mode==="live"?"Минимум 10 USD. Выплата в USDT.":"Только тестовые средства."}
          </small>
        </form>
        {mutation.error && <ErrorNotice error={mutation.error} />}
        <p role="status">{mutation.success}</p>
      </Card>
      <h2>История выводов</h2>
      {r.error && <ErrorNotice error={r.error} retry={r.reload} />}{" "}
      {r.busy ? (
        <Loading />
      ) : (
        r.data && (
          <>
            {!r.data.items.length ? (
              <Empty>{mode==="test"?"Тестовых заявок пока нет.":"Заявок на вывод пока нет."}</Empty>
            ) : (
              r.data.items.map((p) => (
                <Card key={p.id} className="partners-payout-row">
                  <div>
                    <b>{usd(p.amount_usd)}</b>
                    <small>{date(p.created_at)} · {p.is_test?"Тестовая":"Реальная"}</small><MoneySource value={p}/>{p.status==="unknown"&&<small>Резерв сохраняется до проверки результата.</small>}
                  </div>
                  <span>{statusText[p.status] || p.status}</span>
                </Card>
              ))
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

function FAQPage() {
  const r = useResource<{ items: FAQ[] }>("/faq");
  return (
    <>
      {r.busy ? (
        <Loading />
      ) : r.error ? (
        <ErrorNotice error={r.error} retry={r.reload} />
      ) : !r.data?.items.length ? (
        <Empty>
          Ответы появятся здесь. За помощью обратитесь к боту GramlyPartners.
        </Empty>
      ) : (
        r.data.items.map((f) => (
          <details className="partners-faq" key={f.id}>
            <summary>{f.question}</summary>
            <p>{f.answer}</p>
          </details>
        ))
      )}
    </>
  );
}

function OwnerCabinet({ session }: { session: Session }) {
  useEffect(()=>{const tg=window.Telegram?.WebApp;const sync=()=>{document.documentElement.dataset.partnersTheme=tg?.colorScheme||"dark"};tg?.onEvent?.("themeChanged",sync);sync();return()=>tg?.offEvent?.("themeChanged",sync)},[]);
  const [routeScreen, setScreen] = useUrlState<Screen>("screen","Главная"),
    [botId, setBotId] = useUrlState<string>("bot_id",""),
    [from, setFrom] = useUrlState<string>("date_from",""),
    [to, setTo] = useUrlState<string>("date_to",""),
    [group, setGroup] = useUrlState<string>("group","day"),
    [mode,setMode]=useUrlState<LedgerMode>("mode",session.ledger_mode),
    [modeDraft,setModeDraft]=useState<LedgerMode>(session.ledger_mode),
    [modeOpen,setModeOpen]=useState(false);
  const screen=screens.includes(routeScreen)||routeScreen==="Ещё"?routeScreen:"Главная";
  const periodInitialized = useRef(false),
    periodTouched = useRef(false);
  const initializePeriod = useCallback((period: Dashboard["period"]) => {
    if (periodInitialized.current) return;
    periodInitialized.current = true;
    if (!periodTouched.current) {
      setFrom(period.date_from);
      setTo(period.date_to);
    }
  }, []);
  const bots = useResource<{ items: Bot[] }>("/bots",false,true);
  const query = params({ bot_id: botId, date_from: from, date_to: to, group, mode });
  const filters = <ReportFilter selection={{botId, from, to, group}} bots={bots.data?.items || []} withGrouping={screen !== "Продажи"} onApply={next => {
    periodTouched.current = true;
    updateUrl({bot_id:next.botId,date_from:next.from,date_to:next.to,group:next.group});
  }}/>;
  useEffect(() => {
    document.title = `${screen} · GramlyPartners`;
  }, [screen]);
  return (
    <div className="partners-app" data-product="partners">
      <aside className="partners-sidebar">
        <Logo />
        <p>
          Партнёрские программы
          <br />в вашем Telegram-боте
        </p>
        <nav aria-label="Разделы кабинета">
          {screens.map((s) => (
            <Button
              key={s}
              variant="ghost"
              aria-current={screen === s ? "page" : undefined}
              onClick={() => setScreen(s)}
            >
              <Icon name={s} />
              {s}
            </Button>
          ))}
        </nav>
        <small>Кабинет владельца</small>
      </aside>
      <main>
        <header className="partners-topbar">
          <Logo />
          <Button variant="ghost" aria-haspopup="dialog" aria-expanded={modeOpen} onClick={()=>{setModeDraft(mode);setModeOpen(true);}} aria-label="Сменить учёт">{mode==="test"?"Тестовый учёт":"Реальный учёт"}</Button>
        </header>
        <div className="partners-page-title">
          <div><h1>{screen === "Главная" ? `Привет, ${session.owner.first_name}!` : screen}</h1>
            <details className="partners-pilot"><summary>{mode==="test"?"Тестовые расчёты · USD":"Реальные расчёты · USD"}</summary><p>{mode==="test"?"Продажи, начисления и выводы этого контура тестовые, реальных переводов нет.":"Здесь учитываются операции реального контура. Тестовые суммы в этот баланс не входят."}</p></details>
          </div>
          <img className="partners-brand-motif" src="/partners/cubigator-wave.png" width="72" height="72" alt="Cubigator — маскот Gramly" />
        </div>
        {["Главная", "Статистика"].includes(screen) && (
          <Stats
            query={query}
            home={screen === "Главная"}
            filters={filters}
            onPayout={() => setScreen("Выплаты")}
            onPeriod={initializePeriod}
          />
        )}
        {screen === "Мои боты" &&
          (bots.busy&&!bots.data ? (
            <Loading />
          ) : bots.error ? (
            <ErrorNotice error={bots.error} retry={bots.reload} />
          ) : (
            <Bots
              bots={bots.data?.items || []}
              reload={bots.reload}
              onStats={(id) => {
                setBotId(String(id));
                setScreen("Статистика");
              }}
            />
          ))}
        {screen === "Продажи" && <>{filters}<Sales query={params({ bot_id: botId, date_from: from, date_to: to, mode })}/></>}
        {screen === "Выплаты" && <Payouts key={mode} mode={mode} />}
        {screen === "FAQ" && <FAQPage />}
        {screen === "Ещё" && (
          <div className="partners-more">
            {(["Продажи", "Выплаты", "FAQ"] as Screen[]).map((s) => (
              <Button key={s} variant="outline" onClick={() => setScreen(s)}>
                <Icon name={s} />
                {s} →
              </Button>
            ))}
          </div>
        )}
        <footer className="partners-footer">
          GramlyPartners · {mode==="test"?"Тестовый контур":"Реальный учёт"}
        </footer>
        {modeOpen&&<Confirm title="Контур расчётов" busy={false} confirmLabel="Показать" onCancel={()=>setModeOpen(false)} onConfirm={()=>{setMode(modeDraft);setModeOpen(false);}}><label>Учёт<select value={modeDraft} onChange={e=>setModeDraft(e.target.value as LedgerMode)}><option value="test">Тестовый</option><option value="live">Реальный</option></select></label><p>Тестовые и реальные суммы, продажи и выплаты хранятся раздельно. Переключение не переводит деньги.</p></Confirm>}
      </main>
      <nav className="partners-mobile-nav" aria-label="Основная навигация">
        {(["Главная", "Статистика", "Мои боты", "Ещё"] as Screen[]).map((s) => (
          <Button
            key={s}
            variant="ghost"
            aria-current={
              screen === s ||
              (s === "Ещё" && ["Продажи", "Выплаты", "FAQ"].includes(screen))
                ? "page"
                : undefined
            }
            onClick={() => setScreen(s)}
          >
            <Icon name={s} />
            <span>{s}</span>
          </Button>
        ))}
      </nav>
    </div>
  );
}

type ChannelGate={allowed:boolean;title:string;url:string;temporarily_unavailable:boolean};
function RequiredChannelGate({gate,onAllowed}:{gate:ChannelGate;onAllowed(gate:ChannelGate):void}){
  const mutation=useMutation();
  return <main className="partners-outside partners-access-gate" data-product="partners"><Logo/><Card><h1>Подпишитесь на новости Gramly</h1><p>{gate.temporarily_unavailable?"Проверка подписки временно недоступна. Попробуйте ещё раз чуть позже.":`Для работы с Partners подпишитесь на ${gate.title||"новостной канал"}, затем вернитесь и проверьте подписку.`}</p><div className="partners-actions">{gate.url&&<a className="partners-channel-link" href={gate.url} target="_blank" rel="noreferrer" onClick={event=>{const tg=window.Telegram?.WebApp;if(tg?.openTelegramLink){event.preventDefault();tg.openTelegramLink(gate.url)}}}>Открыть канал ↗</a>}<Button loading={mutation.busy} onClick={async()=>{const result=await mutation.run<ChannelGate>("/required-channel/check",{});if(result)onAllowed(result)}}>Проверить подписку</Button></div>{mutation.error&&<ErrorNotice error={mutation.error}/>}<small>Подключённые боты, баланс и история сохраняются.</small></Card></main>;
}
function GatedCabinet({session}:{session:Session}){
  const r=useResource<ChannelGate>("/required-channel"),[forced,setForced]=useState<ChannelGate|null>(null);
  useEffect(()=>{const gate=(event:Event)=>setForced({allowed:false,...(event as CustomEvent).detail});window.addEventListener("gramly:partners-gate",gate);return()=>window.removeEventListener("gramly:partners-gate",gate)},[]);
  useEffect(()=>{if(r.data)setForced(null)},[r.data]);
  const gate=forced||r.data;
  if(!gate)return <main className="partners-outside" data-product="partners"><Logo/>{r.error?<ErrorNotice error={r.error} retry={r.reload}/>:<Loading/>}</main>;
  if(!gate.allowed)return <RequiredChannelGate gate={gate} onAllowed={value=>{setForced(value);r.reload()}}/>;
  return <OwnerCabinet session={session}/>;
}
function App() {
  const [session, setSession] = useState<Session | null>(null),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(true),
    [retry, setRetry] = useState(0),
    [storefront, setStorefront] = useState<{ url: string | null } | null>(null);
  useEffect(() => {
    let stopped = false;
    void (async () => {
      setLoading(true);
      setError("");
      try {
        const store = await partnersApi<{ enabled: boolean; url: string | null }>("/storefront")
          .catch(error => {
            if (error instanceof PartnersError && error.status === 404) return null;
            throw error;
          });
        if (store?.enabled) { if (!stopped) setStorefront(store); return; }
        await loadTelegramSdk();
        const tg = window.Telegram?.WebApp;
        tg?.ready();
        tg?.expand();
        document.documentElement.dataset.partnersTheme =
          tg?.colorScheme || "dark";
        if (!tg?.initData)
          throw new Error(
            "Откройте «Личный кабинет» в Telegram-боте GramlyPartners.",
          );
        const result = await partnersApi<Session>("/session/telegram", {
          method: "POST",
          headers: { "Idempotency-Key": mutationKey() },
          body: JSON.stringify({ init_data: tg.initData }),
        });
        if (!stopped) setSession(result);
      } catch (e) {
        if (!stopped)
          setError(e instanceof Error ? e.message : "Кабинет не открылся");
      } finally {
        if (!stopped) setLoading(false);
      }
    })();
    return () => {
      stopped = true;
    };
  }, [retry]);
  if (loading)
    return (
      <div className="partners-outside" data-product="partners">
        <Logo />
        <Loading />
      </div>
    );
  if (storefront) return <main className="partners-outside" data-product="partners">
    <h1>Кружочки</h1><p>Лента, магазин и покупки доступны в Telegram.</p>
    {storefront.url && <a className="button" href={storefront.url}>Открыть «Кружочки»</a>}
  </main>;
  if (error)
    return (
      <main className="partners-outside" data-product="partners">
        <Logo />
        <h1>Вход в GramlyPartners</h1>
        <ErrorNotice error={error} retry={() => setRetry((v) => v + 1)} />
      </main>
    );
  return session ? <GatedCabinet session={session} /> : null;
}
class Boundary extends React.Component<
  { children: React.ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <main className="partners-outside" data-product="partners">
        <h1>Кабинет не загрузился</h1>
        <p>Перезапустите экран и проверьте последнее действие в истории.</p>
        <Button onClick={() => location.reload()}>Перезапустить</Button>
      </main>
    ) : (
      this.props.children
    );
  }
}
createRoot(document.getElementById("root")!).render(
  <Boundary>
    <App />
  </Boundary>,
);
