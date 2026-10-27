import React, { useEffect, useRef, useState } from "react";
import { api, requestId } from "./api";
import { PageIntro, DetailStrip, WorkspaceIcon } from "./miniapp-workspace";
import { DelayField } from "./editor/composer";
import { ExitDialog } from "./editor/exit-dialog";
import { delayLabel } from "./editor/types";

export type Trigger = "idle" | "join_request" | "joined" | "text";
export const triggerNames: Record<Trigger, string> = {
  idle: "Бездействие",
  join_request: "Заявка в канал",
  joined: "Вступление в канал",
  text: "Текстовое сообщение",
};
export type ScenarioValues = {
  name: string;
  trigger: Trigger;
  channel_id: number | null;
  idle_seconds: number;
  repeat: boolean;
  continue_after_subscription: boolean;
  enabled: boolean;
};
type Scenario = ScenarioValues & {
  id: number;
  flow_id: number;
  bot_id: number;
  revision: number;
  availability_error: string;
};
export type ChannelChoice = { id: number; title: string };
export const blankScenario = (): ScenarioValues => ({
  name: "Новый сценарий",
  trigger: "idle",
  channel_id: null,
  idle_seconds: 3600,
  repeat: true,
  continue_after_subscription: false,
  enabled: false,
});

export function scenarioProblem(value: ScenarioValues): string {
  if (!value.name.trim() || value.name.trim().length > 128)
    return "Укажите название сценария до 128 символов";
  if (
    (value.trigger === "joined" || value.trigger === "join_request") &&
    !value.channel_id
  )
    return "Выберите подключённый канал события";
  if (value.idle_seconds < 60 || value.idle_seconds > 15552000)
    return "Укажите интервал от 1 минуты до 180 дней";
  return "";
}

// Trigger to Action by uğur sözen (21st / Beste, MIT), adapted to Gramly data and icons.
export function ScenarioRecipe({ value, channels }: { value: ScenarioValues; channels: ChannelChoice[] }) {
  const channel = channels.find((item) => item.id === value.channel_id)?.title;
  const detail = value.trigger === "idle" ? `Через ${delayLabel(value.idle_seconds)}`
    : value.channel_id ? channel || "Канал недоступен" : value.trigger === "text" ? "Новое личное текстовое сообщение" : "Выберите канал события";
  return (
    <div className="scenario-recipe" aria-label="Событие и действие сценария">
      <div className="scenario-recipe__row">
        <span className="scenario-recipe__icon"><WorkspaceIcon name={value.trigger === "text" ? "message" : value.trigger === "idle" ? "spark" : "people"} /></span>
        <div><small>Когда</small><strong>{triggerNames[value.trigger]}</strong><p>{detail}</p></div>
      </div>
      <span className="scenario-recipe__connector" aria-hidden="true">↓</span>
      <div className="scenario-recipe__row scenario-recipe__row--action">
        <span className="scenario-recipe__icon"><WorkspaceIcon name="send" /></span>
        <div><small>Тогда</small><strong>{value.name.trim() || "Новая цепочка"}</strong><p>Запустить цепочку сообщений</p></div>
      </div>
    </div>
  );
}

export function ScenarioFields({
  value,
  onChange,
  channels,
  showEnabled = true,
}: {
  value: ScenarioValues;
  onChange: (value: ScenarioValues) => void;
  channels: ChannelChoice[];
  showEnabled?: boolean;
}) {
  return (
    <div className="feature-form-grid">
      <label>
        Название сценария
        <input
          required
          maxLength={128}
          value={value.name}
          onChange={(e) => onChange({ ...value, name: e.target.value })}
        />
      </label>
      <label>
        Событие запуска
        <select
          value={value.trigger}
          onChange={(e) =>
            onChange({
              ...value,
              trigger: e.target.value as Trigger,
              channel_id: null,
            })
          }
        >
          {Object.entries(triggerNames).map(([key, name]) => (
            <option key={key} value={key}>
              {name}
            </option>
          ))}
        </select>
      </label>
      {(value.trigger === "joined" || value.trigger === "join_request") && (
        <label>
          Канал события
          <select
            required
            value={value.channel_id ?? ""}
            onChange={(e) =>
              onChange({ ...value, channel_id: Number(e.target.value) || null })
            }
          >
            <option value="">Выберите подключённый канал</option>
            {channels.map((c) => (
              <option key={c.id} value={c.id}>
                {c.title}
              </option>
            ))}
          </select>
          <small>
            Один сценарий на событие и канал. Права бота проверяются перед
            включением.
          </small>
        </label>
      )}
      {value.trigger === "idle" && (
        <>
          <DelayField
            value={value.idle_seconds}
            onChange={(idle_seconds) => onChange({ ...value, idle_seconds })}
            label="Интервал бездействия"
          />
          <small>
            От 1 минуты до 180 дней. После завершения цепочки начинается новый
            полный интервал.
          </small>
          <label className="feature-check">
            <input
              type="checkbox"
              checked={value.repeat}
              onChange={(e) => onChange({ ...value, repeat: e.target.checked })}
            />
            Повторять после завершения
          </label>
          <label className="feature-check">
            <input
              type="checkbox"
              checked={value.continue_after_subscription}
              onChange={(e) =>
                onChange({
                  ...value,
                  continue_after_subscription: e.target.checked,
                })
              }
            />
            Продолжать после подписки
          </label>
        </>
      )}
      {showEnabled && (
        <label className="feature-check">
          <input
            type="checkbox"
            checked={value.enabled}
            onChange={(e) => onChange({ ...value, enabled: e.target.checked })}
          />
          Сценарий включён
        </label>
      )}
    </div>
  );
}

function ScenarioForm({
  initial,
  channels,
  busy,
  error,
  onSave,
  onClose,
}: {
  initial: ScenarioValues;
  channels: ChannelChoice[];
  busy: boolean;
  error: string;
  onSave: (value: ScenarioValues) => void;
  onClose: () => void;
}) {
  const [value, setValue] = useState(initial),
    [leave, setLeave] = useState(false);
  const dirty = JSON.stringify(value) !== JSON.stringify(initial);
  const [problem, setProblem] = useState("");
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const issue = scenarioProblem(value);
    if (issue) {
      setProblem(issue);
      return;
    }
    setProblem("");
    onSave(value);
  };
  return (
    <form
      noValidate
      className="feature-panel feature-config"
      onSubmit={submit}
      aria-busy={busy}
    >
      <header>
        <span className="feature-kicker">СОБЫТИЕ → ЦЕПОЧКА</span>
        <h3>Когда начать разговор</h3>
        <p>
          Новое настроенное событие переключает цепочку. Уже отправленные
          сообщения сохраняются.
        </p>
      </header>
      {(error || problem) && (
        <p className="composer-error" role="alert">
          {problem || error}
        </p>
      )}
      <ScenarioRecipe value={value} channels={channels} />
      <fieldset disabled={busy}>
        <ScenarioFields
          value={value}
          onChange={setValue}
          channels={channels}
          showEnabled={"id" in initial}
        />
      </fieldset>
      <footer>
        <button
          className="button ghost"
          type="button"
          disabled={busy}
          onClick={() => (dirty ? setLeave(true) : onClose())}
        >
          Назад
        </button>
        <button className="button acid" disabled={busy} type="submit">
          {busy ? "Сохраняем…" : "Сохранить настройки"}
        </button>
      </footer>
      {leave && (
        <ExitDialog
          title="Оставить несохранённые настройки?"
          description="Изменения события в этой форме ещё не сохранены."
          busy={busy}
          saveLabel="Выйти без сохранения"
          onSave={onClose}
          onCancel={() => setLeave(false)}
        />
      )}
    </form>
  );
}

export function ScenariosPage({
  bots,
  activeBot,
  onBotChange,
  onEdit,
}: {
  bots: { id: number; username: string }[];
  activeBot: number | null;
  onBotChange: (id: number) => void;
  onEdit: (flow: { id: number; name: string; kind: string }) => void;
}) {
  const [data, setData] = useState<{
      enabled: boolean;
      scenarios: Scenario[];
      channels: ChannelChoice[];
    } | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState("");
  const [selected, setSelected] = useState<Scenario | "new" | null>(null),
    [removing, setRemoving] = useState<Scenario | null>(null);
  const version = useRef(0),
    retry = useRef<{ body: string; key: string } | null>(null);
  async function load() {
    if (!activeBot) return;
    const run = ++version.current;
    setBusy(true);
    setError("");
    try {
      const next = await api<NonNullable<typeof data>>(
        `/bots/${activeBot}/scenarios`,
      );
      if (run === version.current) setData(next);
    } catch (e) {
      if (run === version.current) setError((e as Error).message);
    } finally {
      if (run === version.current) setBusy(false);
    }
  }
  useEffect(() => {
    setData(null);
    setSelected(null);
    void load();
    return () => {
      version.current++;
    };
  }, [activeBot]);
  async function save(value: ScenarioValues) {
    if (!activeBot || selected === null) return;
    setBusy(true);
    setError("");
    const fresh = selected === "new";
    const path = fresh
      ? `/bots/${activeBot}/scenarios`
      : `/scenarios/${selected.id}`;
    const body = JSON.stringify(
      fresh
        ? { ...value, enabled: undefined }
        : { ...value, expected_revision: selected.revision },
    );
    if (retry.current?.body !== path + body)
      retry.current = { body: path + body, key: requestId() };
    try {
      await api(path, {
        method: fresh ? "POST" : "PATCH",
        body,
        headers: { "Idempotency-Key": retry.current.key },
      });
      retry.current = null;
      setSelected(null);
      setNotice(
        fresh
          ? "Сценарий создан. Добавьте сообщения и опубликуйте цепочку."
          : "Настройки сценария сохранены",
      );
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function remove() {
    if (!removing) return;
    setBusy(true);
    try {
      await api(`/scenarios/${removing.id}`, {
        method: "DELETE",
        body: JSON.stringify({ expected_revision: removing.revision }),
      });
      setRemoving(null);
      setNotice("Сценарий удалён. Отправленные сообщения сохранены.");
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="feature-workspace">
      <PageIntro
        eyebrow="ДИАЛОГ В НУЖНЫЙ МОМЕНТ"
        title="Сценарии"
        description="Один повод написать — последовательность полезных сообщений. Доступно на всех тарифах."
      />
      {bots.length > 0 && (
        <label className="feature-bot-select">
          Отправляющий бот
          <select
            aria-label="Бот сценариев"
            value={activeBot ?? ""}
            disabled={busy || selected !== null}
            onChange={(e) => onBotChange(Number(e.target.value))}
          >
            {bots.map((b) => (
              <option key={b.id} value={b.id}>
                @{b.username}
              </option>
            ))}
          </select>
        </label>
      )}
      {!bots.length && (
        <div className="feature-panel">
          <h3>Сначала подключите бота</h3>
          <p>
            Откройте «Мои боты» в Telegram, подключите бота и вернитесь сюда.
          </p>
        </div>
      )}
      {notice && (
        <p role="status" className="composer-notice">
          {notice}
        </p>
      )}
      {selected !== null && data ? (
        <ScenarioForm
          key={
            selected === "new" ? "new" : `${selected.id}:${selected.revision}`
          }
          initial={selected === "new" ? blankScenario() : selected}
          channels={data.channels}
          busy={busy}
          error={error}
          onSave={(value) => void save(value)}
          onClose={() => {
            setSelected(null);
            setError("");
          }}
        />
      ) : (
        <>
          {error && (
            <p role="alert" className="composer-error">
              {error}
              <button onClick={() => void load()}>Повторить</button>
            </p>
          )}
          {busy && <p role="status">Загружаем сценарии…</p>}
          {data && !data.enabled && (
            <div className="feature-panel">
              <h3>Сценарии готовятся к запуску</h3>
              <p>Существующие приветствия работают в обычном режиме.</p>
            </div>
          )}
          {data?.enabled && (
            <>
              <DetailStrip
                items={[
                  { label: "Сценарии", value: data.scenarios.length },
                  {
                    label: "Включены",
                    value: data.scenarios.filter((s) => s.enabled).length,
                  },
                  { label: "Начало", value: "Только новые события" },
                ]}
              />
              <div className="feature-section-title">
                <h3>Ваши сценарии</h3>
                <button
                  className="button acid"
                  disabled={busy}
                  onClick={() => {
                    setSelected("new");
                    setError("");
                  }}
                >
                  Создать сценарий
                </button>
              </div>
              {!data.scenarios.length && (
                <div className="feature-panel feature-empty">
                  <WorkspaceIcon name="spark" />
                  <h3>Начните с одного события</h3>
                  <p>
                    Например, напомните о себе через час после последнего
                    сообщения. Пользователь должен сначала запустить вашего
                    бота.
                  </p>
                </div>
              )}
              <div className="scenario-cards">
                {data.scenarios.map((item) => (
                  <article
                    className="feature-panel scenario-card"
                    key={item.id}
                  >
                    <header>
                      <span
                        className={`feature-status ${item.enabled ? "is-on" : ""}`}
                      >
                        {item.enabled ? "Включён" : "На паузе"}
                      </span>
                      <h3>{item.name}</h3>
                    </header>
                    <ScenarioRecipe value={item} channels={data.channels} />
                    {item.availability_error && (
                      <p className="composer-error" role="status">
                        {item.availability_error}
                      </p>
                    )}
                    <footer>
                      <button
                        className="button acid"
                        onClick={() =>
                          onEdit({
                            id: item.flow_id,
                            name: item.name,
                            kind: "scenario",
                          })
                        }
                      >
                        Сообщения
                      </button>
                      <button
                        className="button ghost"
                        onClick={() => {
                          setSelected(item);
                          setError("");
                        }}
                      >
                        Настройки
                      </button>
                      <button
                        className="feature-danger"
                        aria-label={`Удалить сценарий ${item.name}`}
                        onClick={() => setRemoving(item)}
                      >
                        Удалить
                      </button>
                    </footer>
                  </article>
                ))}
              </div>
              <p className="feature-footnote">
                /stop останавливает сценарии и таймеры. Заявка в канал обновляет
                отсчёт; фактическая подписка приостанавливает бездействие, если
                продолжение после подписки выключено.
              </p>
            </>
          )}
        </>
      )}
      {removing && (
        <ExitDialog
          title="Удалить сценарий?"
          description={`«${removing.name}» больше не будет запускаться. Отправленные сообщения и история сохранятся.`}
          busy={busy}
          saveLabel="Удалить сценарий"
          error={error}
          onSave={() => void remove()}
          onCancel={() => setRemoving(null)}
        />
      )}
    </section>
  );
}
