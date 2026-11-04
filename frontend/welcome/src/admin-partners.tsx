import React, { useEffect, useState } from "react";
import { Button } from "@santi020k/lumen-react";
import { allowed, LedgerMode, TeamIdentity } from "./partners/api";
import {
  ManagementPanel,
  ManagementPanelName,
  managementPanels,
} from "./partners/management";
import { TeamPanel, TeamPanelName, teamPanels } from "./partners/team";
import {
  Confirm,
  Empty,
  ErrorNotice,
  Loading,
  useResource,
} from "./partners/shared";
import "./partners/partners.css";
import "./admin-partners.css";
type Panel = ManagementPanelName | TeamPanelName;
type LeaveGuard = (leave: () => void) => void;
export default function AdminPartners({
  onLeaveGuard,
}: {
  onLeaveGuard?: (guard: LeaveGuard | null) => void;
}) {
  const identity = useResource<TeamIdentity>("/session", true),
    [panel, setPanel] = useState<Panel>("Обзор"),
    [mode, setMode] = useState<LedgerMode | null>(null),
    [dirty, setDirty] = useState(false),
    [leave, setLeave] = useState<(() => void) | null>(null);
  const guard: LeaveGuard = (go) => (dirty ? setLeave(() => go) : go());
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
  const effectiveMode = mode ?? identity.data?.ledger_mode ?? "test";
  const available = identity.data
    ? [...managementPanels, ...teamPanels].filter(([, permission]) =>
        allowed(identity.data!, permission),
      )
    : [];
  const selected = available.some(([name]) => name === panel)
    ? panel
    : available[0]?.[0];
  if (identity.busy) return <Loading />;
  if (identity.error)
    return (
      <ErrorNotice
        error={
          identity.status === 403
            ? "Доступ GramlyPartners не назначен. Вход через SSO сам по себе не даёт прав в Partners."
            : identity.error
        }
        retry={identity.reload}
      />
    );
  if (!identity.data || !selected)
    return (
      <Empty>
        Разделы GramlyPartners не назначены. Обратитесь к администратору.
      </Empty>
    );
  return (
    <section className="partners-admin" data-product="partners">
      <div className="partners-section-heading">
        {["Обзор", "Продажи", "Выплаты"].includes(selected) && (
          <label>
            Учёт
            <select
              value={effectiveMode}
              onChange={(e) => {
                const value = e.target.value as LedgerMode;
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
      <nav className="partners-admin-nav" aria-label="Разделы GramlyPartners">
        {available.map(([name]) => (
          <Button
            key={name}
            variant="ghost"
            aria-current={selected === name ? "page" : undefined}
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
        {teamPanels.some(([name]) => name === selected) ? (
          <TeamPanel
            panel={selected as TeamPanelName}
            scope={true}
            access={identity.data}
            onDirty={setDirty}
            onAccessRefresh={identity.reload}
          />
        ) : (
          <ManagementPanel
            panel={selected as ManagementPanelName}
            scope={true}
            mode={effectiveMode}
            access={identity.data}
            onDirty={setDirty}
            guard={guard}
          />
        )}
      </div>
      {leave && (
        <Confirm
          title="Выйти без сохранения?"
          busy={false}
          onCancel={() => setLeave(null)}
          onConfirm={() => {
            const go = leave;
            setDirty(false);
            setLeave(null);
            go();
          }}
        >
          <p>Несохранённые изменения будут потеряны при переходе.</p>
        </Confirm>
      )}
    </section>
  );
}
