import React, { useEffect, useRef, useState } from "react";
import { api, requestId } from "./api";
import { openOwnerBotFlow } from "./owner-bot-navigation";
import { PageIntro, WorkspaceIcon } from "./miniapp-workspace";
import { FlowDialog } from "./editor/flow-dialog";
import { ExitDialog } from "./editor/exit-dialog";
import {
  ContentComparison,
  type PackageComparison,
} from "./content-comparison";
import {
  blankScenario,
  scenarioProblem,
  ScenarioFields,
  type ScenarioValues,
  type ChannelChoice,
} from "./scenarios";

type BotChoice = { id: number; username: string; display_name?: string };
type FlowChoice = {
  id: number;
  flow_id: number | null;
  bot_id: number;
  name: string;
  kind: string;
  removed: boolean;
  scenario: Record<string, unknown>;
};
type SetupEvent = {
  id: number;
  kind: string;
  comment: string;
  created_at: string;
  author: "owner" | "delegate";
  context: Record<string, unknown>;
};
type SetupRequest = {
  id: number;
  owner_label?: string;
  role: "owner" | "delegate";
  status: string;
  status_label: string;
  revision: number;
  package_revision: number;
  invite_claimed?: boolean;
  delegate_username: string;
  note: string;
  payload_purged: boolean;
  flows: FlowChoice[];
  history: SetupEvent[];
  bot_names: string[];
  bots: { id: number; name: string; channels: ChannelChoice[] }[];
  invite_token?: string;
  comparison?: PackageComparison;
};
const openStatuses = ["sent", "accepted", "in_work", "awaiting_owner"];
const eventNames: Record<string, string> = {
  sent: "Заявка отправлена",
  access_granted: "Аккаунт настройщика подтверждён",
  take: "Принята в работу",
  start: "Начата настройка",
  saved: "Сохранена цепочка",
  flow_changed: "Изменён состав пакета",
  scenario_added: "Добавлен сценарий",
  submit: "Передано на проверку",
  reviewed: "Владелец открыл сравнение",
  return: "Возвращено на доработку",
  cancel: "Заявка отменена",
  published: "Пакет опубликован",
  comment: "Комментарий",
  reissue: "Приглашение перевыпущено",
  access_revoked: "Временный доступ закрыт",
};
const dateText = (value: string) =>
  new Intl.DateTimeFormat("ru", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));

function CreateForm({
  bots,
  busy,
  error,
  onCreate,
  onClose,
  botUsername,
}: {
  bots: BotChoice[];
  busy: boolean;
  error: string;
  onCreate: (value: {
    bot_ids: number[];
    username: string;
    note: string;
  }) => void;
  onClose: () => void;
  botUsername: string;
}) {
  const [selected, setSelected] = useState<number[]>([]),
    [username, setUsername] = useState(""),
    [note, setNote] = useState(""),
    [review, setReview] = useState(false),
    [leave, setLeave] = useState(false);
  const dirty = selected.length > 0 || !!username || !!note;
  const [problem, setProblem] = useState("");
  const close = () => (dirty ? setLeave(true) : onClose());
  return (
    <form
      noValidate
      className="feature-panel feature-config"
      onSubmit={(e) => {
        e.preventDefault();
        if (!selected.length) {
          setProblem("Выберите хотя бы одного бота");
          setReview(false);
          return;
        }
        if (!/^@?[A-Za-z0-9][A-Za-z0-9_]{0,31}$/.test(username)) {
          setProblem("Укажите Telegram username: латиница, цифры и _");
          setReview(false);
          return;
        }
        if (note.length > 2000) {
          setProblem("Описание — до 2000 символов");
          return;
        }
        setProblem("");
        if (review) onCreate({ bot_ids: selected, username, note });
        else setReview(true);
      }}
    >
      <header>
        <span className="feature-kicker">
          БЕСПЛАТНО · ВЫ ВЫБИРАЕТЕ НАСТРОЙЩИКА
        </span>
        <h3>{review ? "Проверьте перед отправкой" : "Новая заявка"}</h3>
      </header>
      {(problem || error) && (
        <p role="alert" className="composer-error">
          {problem || error}
        </p>
      )}
      {!bots.length ? (
        <>
          <p>Сначала подключите бота. После подключения вернём вас к заявке.</p>
          <a
            className="button acid"
            href={`https://t.me/${botUsername}?start=setup_create`}
            onClick={event => {
              event.preventDefault();
              event.stopPropagation();
              openOwnerBotFlow(botUsername, "setup_create");
            }}
          >
            Подключить бота в Telegram
          </a>
        </>
      ) : (
        <fieldset disabled={busy}>
          {review ? (
            <>
              <dl className="feature-summary">
                <div>
                  <dt>Боты</dt>
                  <dd>
                    {bots
                      .filter((b) => selected.includes(b.id))
                      .map((b) => b.display_name || "@" + b.username)
                      .join(", ")}
                  </dd>
                </div>
                <div>
                  <dt>Настройщик</dt>
                  <dd>@{username.replace(/^@/, "")}</dd>
                </div>
              </dl>
              <p className="feature-comment">{note}</p>
              <p>
                После отправки редактирование выбранных цепочек будет
                заморожено. Настройщик работает с отдельными черновиками;
                публикация — только после вашего принятия всего пакета.
              </p>
            </>
          ) : (
            <div className="feature-form-grid">
              <fieldset className="feature-bot-choices">
                <legend>Боты для настройки</legend>
                {bots.map((bot) => (
                  <label className="feature-check" key={bot.id}>
                    <input
                      type="checkbox"
                      checked={selected.includes(bot.id)}
                      onChange={(e) =>
                        setSelected(
                          e.target.checked
                            ? [...selected, bot.id]
                            : selected.filter((id) => id !== bot.id),
                        )
                      }
                    />
                    <span>
                      {bot.display_name || "@" + bot.username}
                      <small>@{bot.username}</small>
                    </span>
                  </label>
                ))}
              </fieldset>
              <label>
                Telegram username настройщика
                <input
                  required
                  pattern="@?[A-Za-z0-9][A-Za-z0-9_]{0,31}"
                  autoCapitalize="none"
                  autoCorrect="off"
                  placeholder="@username"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  maxLength={33}
                />
              </label>
              <label>
                Что нужно настроить
                <textarea
                  className="resize-none"
                  rows={4}
                  maxLength={2000}
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="Расскажите о канале, нужных сообщениях и сценариях"
                />
              </label>
            </div>
          )}
          <p className="feature-footnote">
            Gramly не берёт плату за эту функцию. Условия и возможную оплату
            работы обсуждайте с настройщиком напрямую.
          </p>
        </fieldset>
      )}
      <footer>
        <button
          type="button"
          className="button ghost"
          disabled={busy}
          onClick={() => (review ? setReview(false) : close())}
        >
          {review ? "Исправить" : "Назад"}
        </button>
        {bots.length > 0 && (
          <button
            className="button acid"
            disabled={busy || !selected.length}
            type="submit"
          >
            {busy
              ? "Отправляем…"
              : review
                ? "Отправить заявку"
                : "Проверить заявку"}
          </button>
        )}
      </footer>
      {leave && (
        <ExitDialog
          title="Оставить незавершённую заявку?"
          description="Заявка ещё не отправлена, черновики ботов не менялись."
          busy={busy}
          saveLabel="Выйти без отправки"
          onSave={onClose}
          onCancel={() => setLeave(false)}
        />
      )}
    </form>
  );
}

function RequestTimeline({
  events,
  more,
  busy,
  onOlder,
}: {
  events: SetupEvent[];
  more: boolean;
  busy: boolean;
  onOlder: () => void;
}) {
  return (
    <div className="feature-panel request-history">
      <header className="feature-section-title">
        <h3>История заявки</h3>
        <span className="feature-kicker">ДЕЙСТВИЯ И КОММЕНТАРИИ</span>
      </header>
      {more && (
        <button className="button ghost" disabled={busy} onClick={onOlder}>
          Показать более ранние события
        </button>
      )}
      <ol>
        {events.map((event) => (
          <li key={event.id}>
            <span className="request-history-dot" aria-hidden="true" />
            <div>
              <header>
                <strong>{eventNames[event.kind] || "Изменение заявки"}</strong>
                <time dateTime={event.created_at}>
                  {dateText(event.created_at)}
                </time>
              </header>
              <small>
                {event.author === "owner" ? "Владелец" : "Настройщик"}
              </small>
              {event.comment && (
                <p className="feature-comment">{event.comment}</p>
              )}
              {Array.isArray(event.context.changed_since_start) &&
                event.context.changed_since_start.length > 0 && (
                  <p className="composer-notice">
                    Опубликованная конфигурация изменилась с начала заявки. Для
                    принятия требуется новое сравнение.
                  </p>
                )}
            </div>
          </li>
        ))}
      </ol>
      {!events.length && <p className="feature-footnote">Событий пока нет</p>}
    </div>
  );
}

function FlowSettings({
  flow,
  channels,
  busy,
  error,
  onSave,
  onClose,
}: {
  flow: FlowChoice;
  channels: ChannelChoice[];
  busy: boolean;
  error: string;
  onSave: (
    name: string,
    removed: boolean,
    scenario: ScenarioValues | null,
  ) => void;
  onClose: () => void;
}) {
  const [name, setName] = useState(flow.name),
    [removed, setRemoved] = useState(flow.removed),
    [scenario, setScenario] = useState<ScenarioValues>({
      ...blankScenario(),
      ...flow.scenario,
      name: flow.name,
    } as ScenarioValues),
    [leave, setLeave] = useState(false);
  const [problem, setProblem] = useState("");
  const dirty =
    name !== flow.name ||
    removed !== flow.removed ||
    JSON.stringify({ ...scenario, name: flow.name }) !==
      JSON.stringify({ ...blankScenario(), ...flow.scenario, name: flow.name });
  return (
    <form
      noValidate
      className="feature-panel feature-config"
      onSubmit={(e) => {
        e.preventDefault();
        const issue =
          flow.kind === "scenario" && !removed
            ? scenarioProblem(scenario)
            : !name.trim()
              ? "Укажите название цепочки"
              : "";
        if (issue) {
          setProblem(issue);
          return;
        }
        setProblem("");
        onSave(
          flow.kind === "scenario" ? scenario.name : name,
          removed,
          flow.kind === "scenario" ? scenario : null,
        );
      }}
    >
      <header>
        <h3>Настройки цепочки в заявке</h3>
        <p>Изменения войдут в общий пакет и потребуют принятия владельцем.</p>
      </header>
      {(problem || error) && (
        <p role="alert" className="composer-error">
          {problem || error}
        </p>
      )}
      <fieldset disabled={busy}>
        {flow.kind === "scenario" ? (
          <ScenarioFields
            value={scenario}
            onChange={setScenario}
            channels={channels}
          />
        ) : (
          <label>
            Название
            <input
              required
              maxLength={128}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
        )}
        <label className="feature-check">
          <input
            type="checkbox"
            checked={removed}
            onChange={(e) => setRemoved(e.target.checked)}
          />
          {flow.kind === "scenario"
            ? "Исключить сценарий из нового пакета"
            : "Пропустить эту цепочку, оставить опубликованную"}
        </label>
        <small>
          Существующий сценарий, исключённый из пакета, будет отключён после
          принятия. Пропущенное приветствие или прощание сохраняется.
        </small>
      </fieldset>
      <footer>
        <button
          type="button"
          className="button ghost"
          disabled={busy}
          onClick={() => (dirty ? setLeave(true) : onClose())}
        >
          Назад
        </button>
        <button className="button acid" disabled={busy}>
          Сохранить в пакет
        </button>
      </footer>
      {leave && (
        <ExitDialog
          title="Оставить несохранённые настройки?"
          busy={busy}
          saveLabel="Выйти без сохранения"
          onSave={onClose}
          onCancel={() => setLeave(false)}
        />
      )}
    </form>
  );
}

export function SetupRequestsPage({
  bots,
  botUsername,
}: {
  bots: BotChoice[];
  botUsername: string;
}) {
  const [items, setItems] = useState<SetupRequest[]>([]),
    [enabled, setEnabled] = useState<boolean | null>(null),
    [hasMore, setHasMore] = useState(false),
    [incoming, setIncoming] = useState(false);
  const [selected, setSelected] = useState<SetupRequest | null>(null),
    [creating, setCreating] = useState(false),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState("");
  const [tab, setTab] = useState<"flows" | "comparison" | "history">("flows"),
    [comparison, setComparison] = useState<PackageComparison | null>(null),
    [reviewHash, setReviewHash] = useState(""),
    [comment, setComment] = useState("");
  const [confirm, setConfirm] = useState<"cancel" | "accept" | null>(null),
    [editor, setEditor] = useState<FlowChoice | null>(null),
    [settings, setSettings] = useState<FlowChoice | null>(null),
    [newScenario, setNewScenario] = useState(false),
    [newValues, setNewValues] = useState(blankScenario),
    [scenarioBot, setScenarioBot] = useState(0),
    [historyMore, setHistoryMore] = useState(false);
  const [invite, setInvite] = useState(""),
    [copyError, setCopyError] = useState(false);
  const retry = useRef<{ body: string; key: string } | null>(null),
    active = useRef(true);
  async function readList(append = false) {
    setBusy(true);
    setError("");
    try {
      const last = items.at(-1)?.id;
      const next = await api<{
        enabled: boolean;
        requests: SetupRequest[];
        has_more: boolean;
      }>(`/setup/requests${append && last ? `?before=${last}` : ""}`);
      if (!active.current) return;
      setEnabled(next.enabled);
      setItems((old) => (append ? [...old, ...next.requests] : next.requests));
      setHasMore(next.has_more);
    } catch (e) {
      if (active.current) setError((e as Error).message);
    } finally {
      if (active.current) setBusy(false);
    }
  }
  async function open(id: number) {
    setBusy(true);
    setError("");
    setSettings(null);
    setNewScenario(false);
    setReviewHash("");
    setComparison(null);
    try {
      const next = await api<SetupRequest>(`/setup/requests/${id}`);
      if (!active.current) return;
      setSelected(next);
      setHistoryMore(next.history.length === 100);
    } catch (e) {
      if (active.current) setError((e as Error).message);
    } finally {
      if (active.current) setBusy(false);
    }
  }
  useEffect(() => {
    active.current = true;
    void readList();
    const entry = Number(new URLSearchParams(location.search).get("request"));
    if (Number.isSafeInteger(entry) && entry > 0) void open(entry);
    return () => {
      active.current = false;
    };
  }, []);
  async function mutate<T>(
    path: string,
    value: unknown,
    method = "POST",
  ): Promise<T> {
    const body = JSON.stringify(value);
    if (retry.current?.body !== path + body)
      retry.current = { body: path + body, key: requestId() };
    const result = await api<T>(path, {
      method,
      body,
      headers: { "Idempotency-Key": retry.current.key },
    });
    retry.current = null;
    return result;
  }
  function apply(next: SetupRequest) {
    setSelected(next);
    setItems((old) =>
      [next, ...old.filter((i) => i.id !== next.id)].sort(
        (a, b) => b.id - a.id,
      ),
    );
    if (next.invite_token) {
      setInvite(`https://t.me/${botUsername}?start=setup_${next.invite_token}`);
      setCopyError(false);
    }
    if (next.comparison) {
      setComparison(next.comparison);
      setReviewHash(next.comparison.package_hash);
      setTab("comparison");
    } else {
      setReviewHash("");
      setComparison(null);
    }
    setHistoryMore(next.history.length === 100);
  }
  async function create(value: {
    bot_ids: number[];
    username: string;
    note: string;
  }) {
    setBusy(true);
    setError("");
    try {
      apply(await mutate<SetupRequest>("/setup/requests", value));
      setCreating(false);
      setNotice("Заявка создана. Передайте одноразовую ссылку настройщику.");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function action(name: string) {
    if (!selected) return;
    setBusy(true);
    setError("");
    try {
      const next = await mutate<SetupRequest>(
        `/setup/requests/${selected.id}/actions/${name}`,
        {
          expected_revision: selected.revision,
          comment,
          review_hash: reviewHash,
        },
      );
      apply(next);
      setComment("");
      setConfirm(null);
      setNotice(
        name === "accept"
          ? "Весь пакет опубликован. Доступ настройщика закрыт."
          : name === "review"
            ? "Сравнение зафиксировано. Проверьте все цепочки перед принятием."
            : "Заявка обновлена",
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function compare() {
    if (!selected) return;
    setBusy(true);
    setError("");
    try {
      setComparison(
        await api<PackageComparison>(
          `/setup/requests/${selected.id}/comparison`,
        ),
      );
      setTab("comparison");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function older() {
    if (!selected?.history[0]) return;
    setBusy(true);
    try {
      const next = await api<{ events: SetupEvent[]; has_more: boolean }>(
        `/setup/requests/${selected.id}/history?before=${selected.history[0].id}`,
      );
      setSelected({
        ...selected,
        history: [...next.events, ...selected.history],
      });
      setHistoryMore(next.has_more);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function saveSettings(
    name: string,
    removed: boolean,
    scenario: ScenarioValues | null,
  ) {
    if (!selected || !settings?.flow_id) return;
    setBusy(true);
    setError("");
    try {
      const values = scenario
        ? Object.fromEntries(
            Object.entries(scenario).filter(([key]) => key !== "name"),
          )
        : undefined;
      apply(
        await mutate<SetupRequest>(
          `/setup/requests/${selected.id}/flows/${settings.flow_id}`,
          {
            name,
            removed,
            scenario: values,
            expected_package_revision: selected.package_revision,
          },
          "PATCH",
        ),
      );
      setSettings(null);
      setNotice("Изменения сохранены в пакет");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function addScenario(e: React.FormEvent) {
    e.preventDefault();
    if (!selected || !scenarioBot) return;
    const issue = scenarioProblem(newValues);
    if (issue) {
      setError(issue);
      return;
    }
    setBusy(true);
    setError("");
    try {
      const { enabled: _, ...values } = newValues;
      apply(
        await mutate<SetupRequest>(
          `/setup/requests/${selected.id}/bots/${scenarioBot}/scenarios`,
          values,
        ),
      );
      setNewScenario(false);
      setNotice("Черновик сценария добавлен. Заполните сообщения.");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const closed = !!selected && !openStatuses.includes(selected.status),
    owner = selected?.role === "owner",
    editable = selected?.role === "delegate" && selected.status === "in_work";
  const visible = items.filter((item) =>
    incoming ? item.role === "delegate" : item.role === "owner",
  );
  return (
    <section className="feature-workspace">
      <PageIntro
        eyebrow="ПОМОЩЬ ЧЕЛОВЕКА, КОТОРОМУ ВЫ ДОВЕРЯЕТЕ"
        title="Настройка приветок"
        description="Передайте сообщения настройщику, проверьте результат и опубликуйте его одним решением. Бесплатно на всех тарифах."
      />
      {notice && (
        <p className="composer-notice" role="status">
          {notice}
        </p>
      )}
      {error && !settings && (
        <p className="composer-error" role="alert">
          {error}
          <button
            disabled={busy}
            onClick={() =>
              selected ? void open(selected.id) : void readList()
            }
          >
            Обновить данные
          </button>
        </p>
      )}
      {creating ? (
        <CreateForm
          bots={bots}
          busy={busy}
          error={error}
          onCreate={(value) => void create(value)}
          onClose={() => setCreating(false)}
          botUsername={botUsername}
        />
      ) : selected ? (
        <>
          <button
            className="back-link"
            disabled={busy}
            onClick={() => {
              setSelected(null);
              setComparison(null);
              setInvite("");
              setComment("");
              setReviewHash("");
              setSettings(null);
              setTab("flows");
            }}
          >
            ← К заявкам
          </button>
          <article className="feature-panel request-overview">
            <header>
              <span className="feature-kicker">
                ЗАЯВКА #{selected.id} ·{" "}
                {owner ? "ВЫ ВЛАДЕЛЕЦ" : "ВЫ НАСТРОЙЩИК"}
              </span>
              <h3>{selected.status_label}</h3>
              <p>{selected.bot_names.join(" · ")}</p>
            </header>
            <div className="request-stage-rail" aria-label="Этапы заявки">
              {[
                "sent",
                "accepted",
                "in_work",
                "awaiting_owner",
                "published",
              ].map((status, index) => (
                <span
                  className={selected.status === status ? "is-current" : ""}
                  key={status}
                  aria-current={selected.status === status ? "step" : undefined}
                >
                  <i>{index + 1}</i>
                  {
                    [
                      "Отправка",
                      "Принятие",
                      "Настройка",
                      "Проверка",
                      "Публикация",
                    ][index]
                  }
                </span>
              ))}
            </div>
            {!owner && selected.owner_label && (
              <p>Клиент: {selected.owner_label}</p>
            )}
            <p className="feature-comment">{selected.note}</p>
            <p className="feature-footnote">
              Настройщик @{selected.delegate_username} · Ревизия пакета{" "}
              {selected.package_revision}
              {!closed && " · Обычное редактирование владельцем заморожено"}
            </p>
            {invite && owner && (
              <div className="request-invite">
                <label>
                  Одноразовая ссылка на 7 дней
                  <input
                    readOnly
                    aria-label="Ссылка приглашения"
                    value={invite}
                    onFocus={(e) => e.target.select()}
                  />
                </label>
                <button
                  className="button ghost"
                  onClick={() =>
                    navigator.clipboard
                      ?.writeText(invite)
                      .then(() => setNotice("Ссылка скопирована"))
                      .catch(() => setCopyError(true))
                  }
                >
                  Копировать ссылку
                </button>
                {copyError && (
                  <p role="status">Выделите ссылку и скопируйте её вручную</p>
                )}
              </div>
            )}
            {!closed && (
              <>
                <div className="request-actions">
                  {!owner &&
                    selected.status === "sent" &&
                    !selected.invite_claimed && (
                      <button
                        className="button acid"
                        disabled={busy}
                        onClick={() => void action("take")}
                      >
                        Принять в работу
                      </button>
                    )}
                  {!owner && selected.status === "accepted" && (
                    <button
                      className="button acid"
                      disabled={busy}
                      onClick={() => void action("start")}
                    >
                      Начать настройку
                    </button>
                  )}
                  {editable && (
                    <button
                      className="button acid"
                      disabled={busy}
                      onClick={() => void action("submit")}
                    >
                      Отправить владельцу на проверку
                    </button>
                  )}
                  {owner &&
                    selected.status === "sent" &&
                    !selected.invite_claimed && (
                      <button
                        className="button ghost"
                        disabled={busy}
                        onClick={() => void action("reissue")}
                      >
                        Перевыпустить приглашение
                      </button>
                    )}
                  {owner && selected.status === "awaiting_owner" && (
                    <button
                      className="button acid"
                      disabled={busy}
                      onClick={() => void action("review")}
                    >
                      Проверить весь пакет
                    </button>
                  )}
                  <button
                    className="feature-danger"
                    disabled={busy}
                    onClick={() => setConfirm("cancel")}
                  >
                    {owner ? "Отменить заявку" : "Отказаться от настройки"}
                  </button>
                </div>
                <label className="feature-comment-field">
                  Комментарий к заявке или решению
                  <textarea
                    className="resize-none"
                    rows={3}
                    maxLength={2000}
                    value={comment}
                    disabled={busy}
                    onChange={(e) => setComment(e.target.value)}
                    placeholder="Укажите, что стоит изменить, или оставьте пояснение"
                  />
                </label>
                <div className="request-actions">
                  <button
                    className="button ghost"
                    disabled={busy || !comment.trim()}
                    onClick={() => void action("comment")}
                  >
                    Добавить комментарий
                  </button>
                  {owner && selected.status === "awaiting_owner" && (
                    <>
                      <button
                        className="button ghost"
                        disabled={busy}
                        onClick={() => void action("return")}
                      >
                        Вернуть на доработку
                      </button>
                      <button
                        className="button acid"
                        disabled={busy || !reviewHash}
                        onClick={() => setConfirm("accept")}
                      >
                        Принять и опубликовать
                      </button>
                    </>
                  )}
                </div>
              </>
            )}
          </article>
          <nav className="feature-tabs" aria-label="Содержимое заявки">
            <button
              aria-current={tab === "flows" ? "page" : undefined}
              onClick={() => setTab("flows")}
            >
              Цепочки
            </button>
            <button
              aria-current={tab === "comparison" ? "page" : undefined}
              disabled={busy}
              onClick={() => void compare()}
            >
              Сравнение изменений
            </button>
            <button
              aria-current={tab === "history" ? "page" : undefined}
              onClick={() => setTab("history")}
            >
              История
            </button>
          </nav>
          {selected.payload_purged && (
            <p className="feature-panel">
              Полные черновики и комментарии удалены после 30 дней. Компактная
              история статусов сохраняется 90 дней.
            </p>
          )}
          {tab === "flows" &&
            (settings ? (
              <FlowSettings
                key={settings.id}
                flow={settings}
                channels={
                  selected.bots.find((b) => b.id === settings.bot_id)
                    ?.channels || []
                }
                busy={busy}
                error={error}
                onSave={(name, removed, scenario) =>
                  void saveSettings(name, removed, scenario)
                }
                onClose={() => {
                  setSettings(null);
                  setError("");
                }}
              />
            ) : (
              <>
                <div className="setup-flow-grid">
                  {selected.flows.map((flow) => (
                    <article
                      className="feature-panel setup-flow-card"
                      key={flow.id}
                    >
                      <span className="feature-kicker">
                        {flow.kind === "scenario"
                          ? "СЦЕНАРИЙ"
                          : flow.kind === "farewell"
                            ? "ПРОЩАНИЕ"
                            : "ПРИВЕТСТВИЕ"}
                      </span>
                      <h3>{flow.name}</h3>
                      <p>
                        {selected.bots.find((b) => b.id === flow.bot_id)?.name}
                      </p>
                      <span className="feature-status">
                        {flow.removed ? "Не входит в публикацию" : "В пакете"}
                      </span>
                      {editable && flow.flow_id && (
                        <footer>
                          <button
                            className="button acid"
                            onClick={() => setEditor(flow)}
                          >
                            Редактировать сообщения
                          </button>
                          <button
                            className="button ghost"
                            onClick={() => setSettings(flow)}
                          >
                            Настройки цепочки
                          </button>
                        </footer>
                      )}
                    </article>
                  ))}
                </div>
                {editable && !newScenario && (
                  <button
                    className="button ghost"
                    onClick={() => {
                      setNewValues(blankScenario());
                      setScenarioBot(selected.bots[0]?.id || 0);
                      setNewScenario(true);
                    }}
                  >
                    Добавить сценарий в заявку
                  </button>
                )}
                {editable && newScenario && (
                  <form
                    noValidate
                    className="feature-panel feature-config"
                    onSubmit={(e) => void addScenario(e)}
                  >
                    <h3>Новый сценарий в пакете</h3>
                    <fieldset disabled={busy}>
                      <label>
                        Бот
                        <select
                          value={scenarioBot}
                          onChange={(e) =>
                            setScenarioBot(Number(e.target.value))
                          }
                        >
                          {selected.bots.map((b) => (
                            <option key={b.id} value={b.id}>
                              {b.name}
                            </option>
                          ))}
                        </select>
                      </label>
                      <ScenarioFields
                        value={newValues}
                        onChange={setNewValues}
                        channels={
                          selected.bots.find((b) => b.id === scenarioBot)
                            ?.channels || []
                        }
                        showEnabled={false}
                      />
                    </fieldset>
                    <footer>
                      <button
                        type="button"
                        className="button ghost"
                        onClick={() => setNewScenario(false)}
                      >
                        Отмена
                      </button>
                      <button
                        className="button acid"
                        disabled={busy || !scenarioBot}
                      >
                        Добавить черновик
                      </button>
                    </footer>
                  </form>
                )}
              </>
            ))}
          {tab === "comparison" &&
            (comparison ? (
              <ContentComparison flows={comparison.flows} closed={closed} />
            ) : (
              <p role="status">Загружаем сравнение…</p>
            ))}
          {tab === "history" && (
            <RequestTimeline
              events={selected.history}
              more={historyMore}
              busy={busy}
              onOlder={() => void older()}
            />
          )}
          {editor && editor.flow_id && (
            <FlowDialog
              flow={{
                id: editor.flow_id,
                name: editor.name,
                kind: editor.kind,
              }}
              setupRequestId={selected.id}
              onClose={() => {
                setEditor(null);
                void open(selected.id);
              }}
            />
          )}
        </>
      ) : (
        <>
          <div className="feature-section-title">
            <nav className="feature-tabs" aria-label="Направление заявок">
              <button
                aria-current={!incoming ? "page" : undefined}
                onClick={() => setIncoming(false)}
              >
                Мои заявки
              </button>
              <button
                aria-current={incoming ? "page" : undefined}
                onClick={() => setIncoming(true)}
              >
                Заявки для меня
              </button>
            </nav>
            <button
              className="button acid"
              disabled={busy || enabled !== true}
              onClick={() => {
                setCreating(true);
                setError("");
              }}
            >
              Создать заявку
            </button>
          </div>
          {busy && <p role="status">Загружаем заявки…</p>}
          {enabled === false && (
            <p className="feature-panel">
              Раздел готовится к запуску. Открытые заявки и отмена остаются
              доступными.
            </p>
          )}
          {!busy && !visible.length && (
            <div className="feature-panel feature-empty">
              <WorkspaceIcon name="people" />
              <h3>
                {incoming ? "Приглашения появятся здесь" : "Пока без заявок"}
              </h3>
              <p>
                {incoming
                  ? "Откройте персональную ссылку от владельца в Telegram. После проверки username заявка появится в этом списке."
                  : "Выберите свои боты и настройщика. Он подготовит сообщения, а окончательное решение останется за вами."}
              </p>
            </div>
          )}
          <div className="setup-request-list">
            {visible.map((item) => (
              <button
                className="feature-panel request-card"
                key={item.id}
                onClick={() => {
                  setInvite("");
                  setTab("flows");
                  setComparison(null);
                  setReviewHash("");
                  void open(item.id);
                }}
              >
                <span className="feature-kicker">ЗАЯВКА #{item.id}</span>
                <span className="feature-status">{item.status_label}</span>
                <strong>@{item.delegate_username}</strong>
                <span>{item.bot_names.join(" · ")}</span>
                <WorkspaceIcon name="arrow" />
              </button>
            ))}
          </div>
          {hasMore && (
            <button
              className="button ghost"
              disabled={busy}
              onClick={() => void readList(true)}
            >
              Загрузить ещё заявки
            </button>
          )}
        </>
      )}
      {confirm && selected && (
        <ExitDialog
          title={
            confirm === "accept"
              ? "Опубликовать весь проверенный пакет?"
              : "Закрыть заявку и отозвать доступ?"
          }
          description={
            confirm === "accept"
              ? `Ревизия ${selected.package_revision}. Боты: ${selected.bot_names.join(", ")}. Все изменения применятся вместе. Обычные черновики владельца сохранятся и потребуют разрешения конфликта.`
              : "Настройщик немедленно потеряет доступ к редактированию. Опубликованные сообщения останутся."
          }
          busy={busy}
          error={error}
          saveLabel={
            confirm === "accept"
              ? "Принять и опубликовать"
              : "Да, закрыть заявку"
          }
          onSave={() => void action(confirm)}
          onCancel={() => setConfirm(null)}
        />
      )}
    </section>
  );
}
