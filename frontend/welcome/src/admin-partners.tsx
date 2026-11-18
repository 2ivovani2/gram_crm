import React, { useEffect, useState } from "react";
import {useUrlState,updateUrl} from "./url-state";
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
import AdminCircles from "./admin-circles";
type Panel = ManagementPanelName | TeamPanelName;
type LeaveGuard = (leave: () => void) => void;
export default function AdminPartners({
  onLeaveGuard,
}: {
  onLeaveGuard?: (guard: LeaveGuard | null) => void;
}) {
  const identity = useResource<TeamIdentity>("/session", true, false, { retainOnAuthError: true }),
    [panel, setPanel] = useUrlState<Panel>("partners_panel", "Обзор"),
    [mode, setMode] = useUrlState<LedgerMode>("partners_mode", identity.data?.ledger_mode || "live"),
    [dirty, setDirty] = useState(false),
    [leave, setLeave] = useState<(() => void) | null>(null);
  const [sessionLocked, setSessionLocked] = useState(false);
  const { reload: reloadIdentity } = identity;
  useEffect(() => {
    const expired = () => { setSessionLocked(true); reloadIdentity(); };
    window.addEventListener("gramly:partners-admin-expired", expired);
    return () => window.removeEventListener("gramly:partners-admin-expired", expired);
  }, [reloadIdentity]);
  useEffect(() => {
    if (!identity.busy && identity.data && !identity.error) setSessionLocked(false);
  }, [identity.busy, identity.data, identity.error]);
  useEffect(() => {
    if (!sessionLocked) return;
    const resume = () => reloadIdentity();
    window.addEventListener("focus", resume);
    return () => window.removeEventListener("focus", resume);
  }, [sessionLocked, reloadIdentity]);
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
  const effectiveMode = mode === "test" ? "test" : "live";
  const available = identity.data
    ? [...managementPanels, ...teamPanels].filter(([, permission]) =>
        allowed(identity.data!, permission),
      )
    : [];
  const selected = available.some(([name]) => name === panel)
    ? panel
    : available[0]?.[0];
  if (identity.data?.circles_enabled) {
    const locked = sessionLocked || identity.status === 401 || identity.status === 403;
    return <>
      {locked ? <section aria-label="Сессия админки">
        <p role="status">Для продолжения войдите в Hello-admin в другой вкладке. Открытая форма сохранится в этой вкладке.</p>
        <a href="/admin/" target="_blank" rel="noopener">Открыть Hello-admin</a>
        <Button type="button" disabled={identity.busy} onClick={reloadIdentity}>Проверить сессию</Button>
      </section> : identity.error && <ErrorNotice error={identity.error} retry={reloadIdentity} />}
      <div hidden={locked}>
        <AdminCircles key={identity.data.username} access={identity.data} onLeaveGuard={onLeaveGuard} />
      </div>
    </>;
  }
  if (identity.busy) return <Loading />;
  if (identity.error)
    return (
      <ErrorNotice
        error={
          identity.status === 403
            ? "Сеанс администратора недоступен. Войдите в Hello-admin заново."
            : identity.error
        }
        retry={identity.reload}
      />
    );
  if (!identity.data || !selected)
    return (
      <Empty>
        Не удалось открыть GramlyPartners. Обновите страницу.
      </Empty>
    );
  return (
    <section className="partners-admin" data-product="partners">
      <div className="partners-section-heading">
        {(
          <label>
            Учёт
            <select
              value={effectiveMode}
              onChange={(e) => {
                const value = e.target.value as LedgerMode;
                guard(() => updateUrl({partners_mode:value,partners_owners_page:null,partners_bots_page:null,partners_sales_page:null,partners_payouts_page:null}));
              }}
            >
              <option value="test">Тестовый</option>
              <option value="live">Реальный</option>
            </select>
          </label>
        )}
      </div>
      <nav className="partners-admin-nav" aria-label="Разделы GramlyPartners">
        {[["Операции", ["Обзор","Владельцы","Боты","Продажи","Выплаты"]], ["Контент", ["Комплекты","Назначения","Уведомления"]], ["Настройки", ["Программы","FAQ","Расчёты"]]].map(([group,names]) => <div className="partners-nav-group" key={String(group)}><span>{group}</span>{available.filter(([name])=>(names as string[]).includes(name)).map(([name]) => (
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
        ))}</div>)}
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
