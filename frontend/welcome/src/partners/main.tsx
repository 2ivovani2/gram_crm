import React, { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { Button, Card } from "@santi020k/lumen-react";
import "@santi020k/lumen-react/styles/critical.css";
import { loadTelegramSdk } from "../telegram-sdk";
import {
  Bot,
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
  statusText,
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
      return `${command}${30 + (i * 660) / Math.max(1, values.length - 1)},${180 - (v / max) * 140}`;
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
            viewBox="0 0 720 220"
            className={`partners-line-chart ${metric === "income" ? "income" : ""}`}
            role="img"
            aria-label={`${metric === "sales" ? "Сумма продаж" : metric === "income" ? "Доход владельца" : "Конверсия"}, ${measured.length} точек. Точные значения в таблице ниже.`}
          >
            <path className="grid" d="M30 40H690M30 110H690M30 180H690" />
            <path className="series" d={points} />
            {values.map((v, i) => v === null ? null : (
              <circle
                key={i}
                cx={30 + (i * 660) / Math.max(1, values.length - 1)}
                cy={180 - (v / max) * 140}
                r="4"
              />
            ))}
            <text x="30" y="208">
              {data.series[0]?.date}
            </text>
            <text x="690" y="208" textAnchor="end">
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
  query,
  home,
  onPayout,
  onPeriod,
}: {
  query: string;
  home: boolean;
  onPayout: () => void;
  onPeriod: (period: Dashboard["period"]) => void;
}) {
  const { data, busy, error, reload } = useResource<Dashboard>(
    `/dashboard?${query}`,
  );
  useEffect(() => {
    if (data) onPeriod(data.period);
  }, [data, onPeriod]);
  if (busy) return <Loading />;
  if (error) return <ErrorNotice error={error} retry={reload} />;
  if (!data) return null;
  return (
    <>
      {home && (
        <div className="partners-kpis" aria-label="Показатели за сегодня">
          <Card>
            <small>Продажи сегодня</small>
            <strong>{data.today.sales_count}</strong>
          </Card>
          <Card>
            <small>Сумма продаж сегодня</small>
            <strong>{usd(data.today.sales_usd)}</strong>
          </Card>
          <Card>
            <small>Ваш доход сегодня</small>
            <strong>{usd(data.today.owner_income_usd)}</strong>
          </Card>
        </div>
      )}
      <div className="partners-dashboard-grid">
        <Card className="partners-balance">
          <Icon name="Выплаты" />
          <h2>Тестовый баланс</h2>
          <strong>{usd(data.balance.available_usd)}</strong>
          <p>
            Доступно для тестовой заявки. Зарезервировано:{" "}
            {usd(data.balance.reserved_usd)}.
          </p>
          <Button onClick={onPayout}>Тестовый вывод →</Button>
          <small>
            75% после комиссии шлюза — владельцу. Реальных переводов нет.
          </small>
        </Card>
        <Chart data={data} />
      </div>
      <div className="partners-kpis period">
        <Card>
          <small>Продажи за период</small>
          <strong>{data.totals.sales_count}</strong>
        </Card>
        <Card>
          <small>Сумма продаж</small>
          <strong>{usd(data.totals.sales_usd)}</strong>
        </Card>
        <Card>
          <small>Ваш доход</small>
          <strong>{usd(data.totals.owner_income_usd)}</strong>
        </Card>
        <Card>
          <small>Конверсия в покупку</small>
          <strong>
            {data.totals.conversion_percent === null
              ? "Нет данных"
              : `${data.totals.conversion_percent}%`}
          </strong>
          <small>
            {data.totals.buyers} покупателей / {data.totals.started_users}{" "}
            запусков
          </small>
        </Card>
      </div>
      <p className="partners-footnote">
        {data.period.date_from} — {data.period.date_to} · Москва ·{" "}
        {data.bots_count} ботов. Тестовые показатели.
      </p>
    </>
  );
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
                  </>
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
              ? "Сценарии остановятся, токен и наш webhook будут удалены. История продаж и начислений сохранится."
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
                      · Тестовая продажа
                    </p>
                    <dl>
                      <div>
                        <dt>Покупка</dt>
                        <dd>{usd(s.gross_usd)}</dd>
                      </div>
                      <div>
                        <dt>Комиссия</dt>
                        <dd>{usd(s.gateway_fee_usd)}</dd>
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

function Payouts() {
  const [page, setPage] = useState(1),
    [amount, setAmount] = useState("");
  const mutation = useMutation();
  const r = useResource<Page<Payout>>(`/payouts?page=${page}`);
  return (
    <>
      <Card>
        <h2>Тестовая заявка на вывод</h2>
        <p>
          Проверка работы баланса и статусов. Реальные деньги не переводятся.
        </p>
        <form
          noValidate
          onSubmit={async (e) => {
            e.preventDefault();
            if (!/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0)
              return;
            const result = await mutation.run("/payouts", {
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
            />
            <Button
              type="submit"
              loading={mutation.busy}
              disabled={
                !/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0
              }
            >
              Создать тестовую заявку
            </Button>
          </div>
          <small id="payout-help">
            Положительная сумма, не более двух знаков после точки. Не больше
            доступного тестового баланса.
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
              <Empty>Тестовых заявок пока нет.</Empty>
            ) : (
              r.data.items.map((p) => (
                <Card key={p.id} className="partners-payout-row">
                  <div>
                    <b>{usd(p.amount_usd)}</b>
                    <small>{date(p.created_at)} · Тест</small>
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

function Cabinet({ session }: { session: Session }) {
  const [screen, setScreen] = useState<Screen>("Главная"),
    [botId, setBotId] = useState(""),
    [from, setFrom] = useState(""),
    [to, setTo] = useState(""),
    [group, setGroup] = useState("day");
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
  const bots = useResource<{ items: Bot[] }>("/bots");
  const query = params({ bot_id: botId, date_from: from, date_to: to, group });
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
        <small>Закрытый тестовый контур</small>
      </aside>
      <main>
        <header className="partners-topbar">
          <Logo />
          <span>Тестовый режим · USD</span>
        </header>
        <div className="partners-test-notice" role="note">
          Закрытый пилот. Продажи, начисления и выводы тестовые. Покупательские
          сценарии «Кружков» пока недоступны.
        </div>
        <div className="partners-page-title">
          <div>
            <span className="partners-eyebrow">GRAMLYPARTNERS / КАБИНЕТ</span>
            <h1>
              {screen === "Главная"
                ? `Привет, ${session.owner.first_name}!`
                : screen}
            </h1>
            <p>
              {screen === "Главная"
                ? "Ваши боты, продажи и доход — в одном месте."
                : "Все суммы в USD. Время отчётов — московское."}
            </p>
          </div>
          <img
            className="partners-brand-motif"
            src="/partners/cubigator-wave.png"
            width="160"
            height="160"
            alt="Cubigator — маскот Gramly"
          />
        </div>
        {["Главная", "Статистика", "Продажи"].includes(screen) && (
          <div className="partners-filters">
            <label>
              Бот
              <select value={botId} onChange={(e) => setBotId(e.target.value)}>
                <option value="">Все боты</option>
                {bots.data?.items.map((b) => (
                  <option value={b.id} key={b.id}>
                    {b.title}
                  </option>
                ))}
              </select>
            </label>
            <label>
              С даты
              <input
                type="date"
                value={from}
                onChange={(e) => {
                  periodTouched.current = true;
                  setFrom(e.target.value);
                }}
              />
            </label>
            <label>
              По дату
              <input
                type="date"
                value={to}
                min={from}
                onChange={(e) => {
                  periodTouched.current = true;
                  setTo(e.target.value);
                }}
              />
            </label>
            {screen !== "Продажи" && (
              <label>
                Группировка
                <select
                  value={group}
                  onChange={(e) => setGroup(e.target.value)}
                >
                  <option value="day">День</option>
                  <option value="week">Неделя</option>
                  <option value="month">Месяц</option>
                  <option value="quarter">Три месяца</option>
                </select>
              </label>
            )}
          </div>
        )}
        {["Главная", "Статистика"].includes(screen) && (
          <Stats
            query={query}
            home={screen === "Главная"}
            onPayout={() => setScreen("Выплаты")}
            onPeriod={initializePeriod}
          />
        )}
        {screen === "Мои боты" &&
          (bots.busy ? (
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
        {screen === "Продажи" && (
          <Sales
            query={params({ bot_id: botId, date_from: from, date_to: to })}
          />
        )}
        {screen === "Выплаты" && <Payouts />}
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
          GramlyPartners · Тестовый контур
        </footer>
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

function App() {
  const [session, setSession] = useState<Session | null>(null),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(true),
    [retry, setRetry] = useState(0);
  useEffect(() => {
    let stopped = false;
    void (async () => {
      setLoading(true);
      setError("");
      try {
        await loadTelegramSdk();
        const tg = window.Telegram?.WebApp;
        tg?.ready();
        tg?.expand();
        document.documentElement.dataset.partnersTheme =
          tg?.colorScheme || "dark";
        if (!tg?.initData)
          throw new Error(
            "Откройте «Личный кабинет» в Telegram-боте GramlyPartners. Вход доступен участникам закрытого пилота.",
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
  if (error)
    return (
      <main className="partners-outside" data-product="partners">
        <Logo />
        <h1>Вход в GramlyPartners</h1>
        <ErrorNotice error={error} retry={() => setRetry((v) => v + 1)} />
      </main>
    );
  return session ? <Cabinet session={session} /> : null;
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
