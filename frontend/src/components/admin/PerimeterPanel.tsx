import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../../api";
import type { AdminAction, AdminTerminal, Factory, InstallationSettings } from "../../types";
import { useLanguage } from "../../i18n";
import { dateLabel } from "../monitoringTypes";

type Config = {
  factory_code: string; enabled: boolean; badge_source: "OPEN" | "EXTERNAL";
  dedup_enabled: boolean; dedup_seconds: number; auto_exit_action_code: string | null;
  auto_cell_exit_enabled: boolean;
  source_clock_correction_enabled: boolean; source_clock_offset_minutes: number;
};
type Presence = { factory_code: string; inside: string[]; recent_events: Array<{id: string; badge: string; direction: string; at: string; auto_cell_exit_event_id: string | null}> };
type ExternalStatus = {provider: string; configured: boolean; reachable: boolean; database: string; server: string | null; driver: string; last_check_at: string | null; status: string; error_category: string | null};
type BadgeTest = {status: "INSIDE" | "OUTSIDE" | "STALE" | "UNKNOWN" | "ERROR"; external_event_time: string | null; effective_event_time: string | null; source_clock_offset_minutes: number; zone_code: number | null; error_category: string | null};
type Role = "CELL" | "PERIMETER_ENTER" | "PERIMETER_EXIT" | "PERIMETER_BOTH";
export function PerimeterPanel({ terminals, actions, onTerminalsChanged }: {terminals: AdminTerminal[]; actions: AdminAction[]; onTerminalsChanged?: () => Promise<void>}) {
  const { t: tr, language } = useLanguage();
  const [terminalRows, setTerminalRows] = useState(terminals);
  useEffect(() => { setTerminalRows(terminals); }, [terminals]);
  const [factories, setFactories] = useState<Factory[]>([]);
  const [factory, setFactory] = useState("");
  useEffect(() => { let active = true; void Promise.all([api.get<Factory[]>("/api/v1/admin/factories"), api.get<InstallationSettings>("/api/v1/admin/installation-settings")]).then(([rows, settings]) => { if (!active) return; setFactories(rows.filter(row => row.active)); setFactory(settings.default_factory_code ?? ""); }).catch(err => setError((err as Error).message)); return () => { active = false; }; }, []);
  const exitActions = actions.filter(a => a.active && a.state_effect === "EXIT" && !a.requires_subaction);
  const requestVersion = useRef(0);
  const changeFactory = (value: string) => {
    // Invalidate pending responses before rendering the next factory.
    requestVersion.current += 1;
    setConfig(null); setPresence(null);
    setFactory(value);
    const url = new URL(window.location.href);
    if (value) url.searchParams.set("factory", value);
    else url.searchParams.delete("factory");
    window.history.replaceState({}, "", url);
  };
  const [config, setConfig] = useState<Config | null>(null);
  const [presence, setPresence] = useState<Presence | null>(null);
  const [externalStatus, setExternalStatus] = useState<ExternalStatus | null>(null);
  const [badge, setBadge] = useState("");
  const [badgeResult, setBadgeResult] = useState<BadgeTest | null>(null);
  const [roles, setRoles] = useState<Record<string, Role>>({});
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    if (!factory) return;
    const version = ++requestVersion.current;
    const [settings, state, currentTerminals] = await Promise.all([
      api.get<Config>(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}`),
      api.get<Presence>(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}/presence`),
      api.get<AdminTerminal[]>("/api/v1/admin/terminals")
    ]);
    if (version !== requestVersion.current) return;
    setConfig(settings); setPresence(state);
    if (factory.toUpperCase() === "ARGANDA") {
      const external = await api.get<ExternalStatus>(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}/external/status`);
      if (version === requestVersion.current) setExternalStatus(external);
    } else setExternalStatus(null);
    if (Array.isArray(currentTerminals)) setTerminalRows(currentTerminals);
  }, [factory]);
  useEffect(() => {
    setNotice(""); setError(""); setConfig(null); setPresence(null);
    void load().catch(e => setError((e as Error).message));
    return () => { requestVersion.current += 1; };
  }, [load]);
  const save = async () => {
    if (!config) return;
    setBusy(true); setError(""); setNotice("");
    try {
      if (config.enabled && config.auto_cell_exit_enabled && !exitActions.some(a => a.code === config.auto_exit_action_code)) { setError(tr("selectEligibleExitError")); return; }
      await api.put(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}`, config);
      await load(); setError(""); setNotice(tr("perimeterSaved"));
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const saveRole = async (code: string) => {
    setBusy(true); setError(""); setNotice("");
    try {
      const saved = await api.put<{code: string; factory_code: string; role: Role}>(`/api/v1/admin/perimeter/terminals/${encodeURIComponent(code)}/role`, {role: roles[code] ?? terminalRows.find(t => t.code === code)?.terminal_role ?? "CELL", factory_code: factory});
      setTerminalRows(rows => rows.map(t => t.code === saved.code ? {...t, factory_code: saved.factory_code, terminal_role: saved.role} : t));
      setRoles(previous => { const next = {...previous}; delete next[code]; return next; });
      await onTerminalsChanged?.();
      setError(""); setNotice(`${tr("terminal")} ${code} ${tr("factoryRoleUpdated")}`);
    } catch(e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const checkExternal = async () => {
    setBusy(true); setError(""); setNotice("");
    try { setExternalStatus(await api.post<ExternalStatus>(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}/external/check`, {})); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const testBadge = async () => {
    setBusy(true); setBadgeResult(null); setError("");
    try { setBadgeResult(await api.post<BadgeTest>(`/api/v1/admin/perimeter/${encodeURIComponent(factory)}/external/test-badge`, {badge})); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  return <div className="admin-stack perimeter-panel">
    {error && <div className="inline-error" role="alert">{error}</div>}
    {notice && !error && <div className="success-notice" role="status">{notice}</div>}
    {config?.badge_source === "EXTERNAL" && <section className="admin-card">
      <div className="section-heading"><div><h3>{tr("externalControlTitle")}</h3><p>{tr("externalAuthorityHelp")}</p></div>
        <span className={`resource-status ${externalStatus?.reachable ? "is-active" : "is-inactive"}`}><span />{externalStatus?.reachable ? "Connected" : !externalStatus?.configured ? "Not configured" : !externalStatus?.last_check_at ? "Not checked" : "Error"}</span>
      </div>
      <div className="form-grid"><div><strong>{tr("externalSourceLabel")}</strong><div>SECURITY_DB</div></div><div><strong>{tr("externalModeLabel")}</strong><div>{tr("readOnly")}</div></div>
        <div><strong>{tr("lastCheckLabel")}</strong><div>{dateLabel(externalStatus?.last_check_at ?? null, language)}</div></div>
        {externalStatus?.error_category && <div><strong>{tr("technicalErrorLabel")}</strong><div>{externalStatus.error_category}</div></div>}
      </div>
      <div className="form-actions"><button className="secondary" disabled={busy} onClick={() => void checkExternal()}>{tr("testExternalConnection")}</button></div>
      <div className="form-grid"><label>{tr("testBadgeLabel")}<input value={badge} maxLength={64} disabled={busy} onChange={e => setBadge(e.target.value)} /></label>
        <div className="form-actions"><button className="secondary" disabled={busy || !badge.trim()} onClick={() => void testBadge()}>{tr("testBadgeButton")}</button></div></div>
      {badgeResult && <div className="success-notice" role="status"><strong>{tr("externalTestResult")}: {badgeResult.status}</strong>{badgeResult.external_event_time && <div>{tr("sourceClockRaw")}: {dateLabel(badgeResult.external_event_time, language)}</div>}{badgeResult.effective_event_time && <div>{tr("sourceClockEffective")}: {dateLabel(badgeResult.effective_event_time, language)}</div>}{badgeResult.error_category && <div>{tr("technicalErrorLabel")}: {badgeResult.error_category}</div>}</div>}
    </section>}
    <section className="admin-card">
      <div className="section-heading"><div><h3>{tr("factorySettings")}</h3><p>{tr("factorySettingsHelp")}</p></div>
        {config && <span className={`resource-status ${config.enabled ? "is-active" : "is-inactive"}`}><span />{config.enabled ? tr("enabled") : tr("disabled")}</span>}
      </div>
      <div className="form-grid">
        <label>{tr("factoryCode")}<select disabled={busy} value={factory} onChange={e => changeFactory(e.target.value)}><option value="">Select factory</option>{factories.map(row => <option key={row.code} value={row.code}>{row.name} · {row.code}</option>)}</select><small>Selected factory: <strong>{factories.find(row => row.code === factory)?.name ?? "Not configured"} ({factory || "—"})</strong></small></label>
        {config && <label>{tr("presenceSource")}<select value={config.badge_source} onChange={e => setConfig({...config, badge_source:e.target.value as Config["badge_source"]})}><option value="OPEN">{tr("openAnyUid")}</option><option value="EXTERNAL" disabled={factory.toUpperCase() !== "ARGANDA"}>{tr("externalArganda")}</option></select></label>}
      </div>
      {config && <>
        <div className="perimeter-switches">
          <label className="switch-control"><input type="checkbox" checked={config.enabled} disabled={busy} onChange={e => setConfig({...config, enabled:e.target.checked})} /><span className="switch-track" aria-hidden="true" />{tr("requireFactoryEntry")}</label>
          <label className="switch-control"><input type="checkbox" checked={config.auto_cell_exit_enabled} disabled={busy} onChange={e => setConfig({...config, auto_cell_exit_enabled:e.target.checked})} /><span className="switch-track" aria-hidden="true" />{tr("autoCellExitEnabled")}</label>
          <label className="switch-control"><input type="checkbox" checked={config.dedup_enabled} disabled={busy} onChange={e => setConfig({...config, dedup_enabled:e.target.checked})} /><span className="switch-track" aria-hidden="true" />{tr("ignoreRepeatedScans")}</label>
        </div>
        {config.badge_source === "EXTERNAL" && <section className="form-section">
          <h3>{tr("sourceClockCorrection")}</h3>
          <p>{tr("sourceClockCorrectionHelp")}</p>
          <label className="switch-control"><input type="checkbox" checked={config.source_clock_correction_enabled} disabled={busy} onChange={e => setConfig({...config, source_clock_correction_enabled:e.target.checked})} /><span className="switch-track" aria-hidden="true" />{tr("sourceClockCorrectionEnabled")}</label>
          <div className="form-grid">
            <label>{tr("sourceClockOffsetMinutes")}<input type="number" min="-720" max="720" step="1" disabled={busy || !config.source_clock_correction_enabled} value={config.source_clock_offset_minutes} onChange={e => setConfig({...config, source_clock_offset_minutes:Number(e.target.value)})} /><small>{tr("sourceClockSignHelp")}</small></label>
            <div><strong>{tr("sourceClockPreview")}</strong><div>{tr("sourceClockRaw")}: 2026-11-03 12:42:13</div><div>{tr("sourceClockEffective")}: {config.source_clock_correction_enabled ? new Date(Date.UTC(2026,10,3,12,42,13)-config.source_clock_offset_minutes*60000).toISOString().replace("T"," ").slice(0,19) : "2026-11-03 12:42:13"} ({tr("madridTime")})</div></div>
          </div>
        </section>}
        <div className="form-grid">
          <label>{tr("scanCooldown")}<input type="number" min="0" max="300" value={config.dedup_seconds} onChange={e => setConfig({...config, dedup_seconds:Number(e.target.value)})} /></label>
          <label>{tr("autoExitAction")}<select disabled={!config.auto_cell_exit_enabled} aria-label={tr("autoExitAction")} value={config.auto_exit_action_code ?? ""} onChange={e => { setConfig({...config, auto_exit_action_code:e.target.value || null}); setNotice(""); setError(""); }}><option value="">{tr("selectExistingExit")}</option>{config.auto_exit_action_code && !exitActions.some(action => action.code === config.auto_exit_action_code) && <option value={config.auto_exit_action_code} disabled>{config.auto_exit_action_code} ({tr("unavailable")})</option>}{exitActions.map(action => <option key={action.code} value={action.code}>{action.label} · {action.code}{action.show_on_terminal === false ? ` (${tr("hidden")})` : ""}</option>)}</select>{exitActions.length === 0 && <small>{tr("noEligibleExit")}</small>}{config.auto_cell_exit_enabled && config.auto_exit_action_code && !exitActions.some(action => action.code === config.auto_exit_action_code) && <small>{tr("savedActionUnavailable")}</small>}</label>
        </div>
        <div className="form-actions"><button className="primary" disabled={busy || !factory} onClick={() => void save()}>{tr("saveFactorySettings")}</button></div>
      </>}
    </section>
    <section className="admin-card">
      <div className="section-heading"><div><h3>{tr("terminalRoles")}</h3><p>{tr("terminalRolesHelp")}</p></div></div>
      <div className="perimeter-terminal-list">{terminalRows.map(terminal => <div key={terminal.code} className="perimeter-terminal-row">
        <div className="perimeter-terminal-name"><strong>{terminal.name}</strong><div className="cell-secondary">{terminal.code}<br />{tr("savedFactory")}: <strong>{terminal.factory_code}</strong><br />{tr("savedRole")}: {terminal.terminal_role === "CELL" ? tr("cell") : terminal.terminal_role === "PERIMETER_ENTER" ? tr("factoryEntrance") : terminal.terminal_role === "PERIMETER_EXIT" ? tr("factoryExit") : tr("factoryEntranceExit")}</div></div>
        <label className="perimeter-role-control"><span className="field-label">{tr("roleToSave")}</span><select aria-label={`${tr("roleToSave")} ${terminal.code}`} value={roles[terminal.code] ?? terminal.terminal_role ?? "CELL"} onChange={e => setRoles({...roles, [terminal.code]:e.target.value as Role})}>
          <option value="CELL">{tr("cell")}</option><option value="PERIMETER_ENTER">{tr("factoryEntrance")}</option>
          <option value="PERIMETER_EXIT">{tr("factoryExit")}</option><option value="PERIMETER_BOTH">{tr("factoryEntranceExit")}</option>
        </select></label>
        <button className="secondary" disabled={busy || !factory || (terminal.factory_code === factory && (roles[terminal.code] ?? terminal.terminal_role ?? "CELL") === terminal.terminal_role)} onClick={() => void saveRole(terminal.code)}>{terminal.factory_code !== factory ? `${tr("assignTo")} ${factory}` : (roles[terminal.code] ?? terminal.terminal_role) !== terminal.terminal_role ? tr("saveRole") : tr("assignmentSaved")}</button>
      </div>)}</div>
      {!terminalRows.length && <div className="empty-state">{tr("noTerminalsConfigured")}</div>}
    </section>
    {config?.badge_source === "EXTERNAL" && <section className="admin-card">
      <div className="section-heading"><div><h3>{tr("localBssData")}</h3><p>{tr("externalAuthorityHelp")}</p></div></div>
      <div className="empty-state">{tr("localBssDataOnly")}</div>
    </section>}
    {config?.badge_source !== "EXTERNAL" && <section className="admin-card">
      <div className="section-heading"><div><h3>{tr("factoryPresence")}</h3><p>{tr("cardsInsideSelected")}</p></div>
        <button className="secondary" disabled={busy} onClick={() => void load().catch(e => setError((e as Error).message))}>{tr("refreshPresence")}</button>
      </div>
      <div className="list-stats"><strong>{presence?.inside.length ?? 0}</strong><span>{tr("cardsInsideFactory")}</span></div>
      {presence?.inside.length ? <div className="action-tags perimeter-presence">{presence.inside.map(badge => <span key={badge}>{badge}</span>)}</div> : <div className="empty-state">{tr("noCardsInside")}</div>}
    </section>}
    {config?.badge_source !== "EXTERNAL" && <section className="admin-card resource-list">
      <div className="list-toolbar perimeter-audit-heading"><div className="section-heading"><div><h3>{tr("recentMovements")}</h3><p>{tr("perimeterHistoryHelp")}</p></div></div></div>
      {presence?.recent_events.length ? <div className="table-wrap"><table><thead><tr><th>{tr("uid")}</th><th>{tr("direction")}</th><th>{tr("time")}</th><th>{tr("autoCellExit")}</th></tr></thead>
        <tbody>{presence.recent_events.map(e => <tr key={e.id}><td><strong>{e.badge}</strong></td><td><span className="status">{e.direction}</span></td><td>{dateLabel(e.at, language)}</td><td><code>{e.auto_cell_exit_event_id ?? "—"}</code></td></tr>)}</tbody></table></div> : <div className="empty-state">{tr("noMovements")}</div>}
    </section>}
  </div>;
}
