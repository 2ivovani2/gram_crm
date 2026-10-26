import React from "react";
import { ChainPreview } from "./editor/composer";
import type { Chain, Keyboard, Media } from "./editor/types";
import { delayLabel } from "./editor/types";
import { triggerNames, type Trigger } from "./scenarios";

export type ContentSnapshot = {
  name?: string;
  kind?: string;
  version_id?: number;
  button_style?: string | null;
  first_delay_seconds?: number;
  scenario?: Record<string, unknown> | null;
  steps?: Array<{
    payload: Record<string, unknown>;
    delay_after_seconds: number;
    attachments: Media[];
    keyboard: {
      kind: string;
      settings: Record<string, unknown>;
      buttons: Array<{
        row: number;
        position: number;
        text: string;
        action_type: string;
        value: string;
        style: string;
      }>;
    } | null;
  }>;
};
export type ComparedFlow = {
  id: number;
  name: string;
  kind: string;
  removed: boolean;
  before: ContentSnapshot;
  current: ContentSnapshot;
  proposed: ContentSnapshot | null;
};
export type PackageComparison = {
  flows: ComparedFlow[];
  live_hash: string;
  package_hash: string;
  package_revision: number;
};
export function snapshotChain(value: ContentSnapshot): Chain {
  return {
    button_style: value.button_style,
    first_delay_seconds: value.first_delay_seconds || 0,
    steps: (value.steps || []).map((step, index) => {
      let keyboard: Keyboard | null = null;
      if (step.keyboard) {
        const rows: Keyboard["rows"] = [];
        for (const button of step.keyboard.buttons) {
          (rows[button.row] ??= []).push({
            text: button.text,
            action_type: button.action_type,
            value: button.value,
            style: button.style,
          });
        }
        keyboard = {
          kind: step.keyboard.kind,
          settings: step.keyboard.settings,
          rows: rows.filter(Boolean),
        };
      }
      return {
        id: index,
        payload: step.payload,
        delay_after_seconds: step.delay_after_seconds,
        attachments: step.attachments,
        keyboard,
      };
    }),
  };
}
function Snapshot({ value }: { value: ContentSnapshot | null }) {
  if (!value?.steps?.length)
    return <p className="feature-footnote">Опубликованных сообщений нет</p>;
  const scenario = value.scenario;
  return (
    <>
      {scenario && (
        <p className="comparison-trigger">
          {triggerNames[scenario.trigger as Trigger] || "Сценарий"}
          {scenario.trigger === "idle"
            ? ` · ${delayLabel(Number(scenario.idle_seconds))}`
            : ""}{" "}
          · {scenario.enabled ? "Включён" : "На паузе"}
          {scenario.trigger === "idle" &&
            ` · Повтор: ${scenario.repeat ? "да" : "нет"} · После подписки: ${scenario.continue_after_subscription ? "продолжать" : "пауза"}`}
        </p>
      )}
      <ChainPreview chain={snapshotChain(value)} scope="owner" />
    </>
  );
}
export function ContentComparison({
  flows,
  closed = false,
  proposalLabel = "Подготовлено настройщиком",
}: {
  flows: ComparedFlow[];
  closed?: boolean;
  proposalLabel?: string;
}) {
  return (
    <div className="content-comparisons">
      {flows.map((flow) => {
        const meaningful = (value: ContentSnapshot | null) =>
          value
            ? {
                name: value.name,
                kind: value.kind,
                first_delay_seconds: value.first_delay_seconds,
                button_style: value.button_style,
                scenario: value.scenario,
                steps: value.steps,
              }
            : null;
        const changed =
          JSON.stringify(meaningful(flow.current)) !==
          JSON.stringify(meaningful(flow.proposed));
        return (
          <article className="feature-panel" key={flow.id}>
            <header className="feature-section-title">
              <div>
                <span className="feature-kicker">
                  {flow.kind === "scenario"
                    ? "СЦЕНАРИЙ"
                    : flow.kind === "farewell"
                      ? "ПРОЩАНИЕ"
                      : "ПРИВЕТСТВИЕ"}
                </span>
                <h3>{flow.name}</h3>
              </div>
              <span className="feature-status">
                {flow.removed
                  ? flow.kind === "scenario" && flow.before.version_id
                    ? "Удаление"
                    : "Пропущено"
                  : !flow.current.version_id
                    ? "Добавление"
                    : changed
                      ? "Изменение"
                      : "Без изменений"}
              </span>
            </header>
            <div className="comparison-columns">
              <section>
                <h4>
                  {closed
                    ? "Сохранённая исходная версия"
                    : "Опубликовано сейчас"}
                </h4>
                <Snapshot value={flow.current} />
              </section>
              <section>
                <h4>{flow.removed ? "Не публикуется" : proposalLabel}</h4>
                {flow.removed ? (
                  <p className="feature-footnote">
                    {flow.kind === "scenario" && flow.before.version_id
                      ? "Сценарий будет отключён при принятии пакета."
                      : "Эта цепочка не изменится при принятии пакета."}
                  </p>
                ) : (
                  <Snapshot value={flow.proposed} />
                )}
              </section>
            </div>
          </article>
        );
      })}
    </div>
  );
}
