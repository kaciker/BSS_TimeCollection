# Lightweight Model B factory rollout

This change retains the existing frontend, physical capture, SECURITY_DB identity
resolution, Oracle catalogue and action editor, deterministic request planner,
outbox, delivery worker and attempt history. It replaces manual employee admission
with automatic state creation on the first new in-scope fact.

## Configuration (one time per installation)

The mode is opt-in. Set the following in the existing Compose env for **API and
worker**, with a new common timezone-aware cutoff at rollout:

- `ORACLE_ACTIVITY_ENABLED=true`
- `ORACLE_ACTIVITY_TRANSMISSION_ENABLED=true`
- `ORACLE_ACTIVITY_AUTOMATIC_FACTORY=ARGANDA`
- Workstation scope is determined dynamically from active cell terminals with
  valid existing Oracle WORK_AREA/MACHINE/CELL mappings in the selected factory.
  The old `ORACLE_ACTIVITY_AUTOMATIC_TERMINALS` variable is ignored; do not
  add or maintain a second terminal list. Confirm the mapped terminals are
  exactly the approved scope before enabling transmission.
- `ORACLE_ACTIVITY_AUTOMATIC_CUTOVER=<actual rollout UTC ISO-8601 timestamp>`
- Company Time: `ORACLE_ACTIVITY_AUTOMATIC_COMPANY=true` and
  `ORACLE_ACTIVITY_FACTORY_PERIMETER_ENABLED=true` only when **factory-wide**
  genuine SECURITY_DB attendance is authorized. It is not possible to determine
  future pilot-cell attendance at the earlier factory entry without an employee list.
  Default false does not submit company movements for the selected factory.

Use the existing Oracle action editor and catalogue; ENTER is inferred from
the configured action state effect (START_WORK requires no activity-mode field),
NO_PRODUCTIVO/BOCADILLO/COMIDA are TRANSITION, END_WORK is END. Do not invent
classifications for other reasons. Company Time ES must exist and be active.
Keep ARGANDA automatic cell closure off. Existing globally enabled DB controls
and mapping revision are reused; a fresh installation creates one global control
row on the first valid new source. If an existing global control is disabled,
do not silently override it: the operator must approve enabling it once.
No eligibility rows, employee activation API calls, employee roster, history
reconciliation or per-worker scripts are needed in this mode.

## Semantics

- Local physical capture remains available. The resolved canonical SECURITY_DB
  identity is used as BADGE; no local worker master is introduced.
- New punches at Oracle-mapped terminals use the derived route only. Unmapped
  terminal events within this selected factory stay local. Adding a valid Oracle
  structure mapping takes effect for subsequent punches without a restart or
  employee enrollment. The legacy sender will not claim any events
  from the selected factory, including older pending captures. No history is
  deleted or replayed. Keep the existing legacy no-match UUID sentinel during
  rollout; leave other factories' settings unchanged.
- The first genuine IN starts an interval. An unmatched first END/OUT stays local
  (no invented opening or closing); a real transition can start its new mapped
  activity without inventing an OUT. The next valid event can continue normally.
- Physical cell exit for a break/nonproductive reason closes the prior Oracle
  activity and opens the reason; physical return closes the reason and opens work.
- Company and workstation intervals remain independent. Factory OUT never
  generates a workstation OUT. Unmatched/invalid facts are visible as exceptions;
  delivery failures and ambiguous HTTP attempts retain existing ordered queue
  protection. Existing delivered derived history must never be reset.
- The normal transmission log includes legacy and derived attempts; details
  expose actual payloads and responses, not fabricated previews.

## Deployment and acceptance

No database migration or destructive cleanup. Take a verified backup, build the
candidate on BuildIm, publish to Harbor, deploy verified digests through the
existing Compose project, and preserve the database and all terminal settings.
Do not deploy until the exact PR head passes backend, frontend and Compose CI.
Set the scope and cutoff once; verify both containers have identical values.
No per-employee setup after deployment. Confirm health and that an employee
with no eligibility/stream can submit a real new punch through a configured
terminal. Check actual derived messages, HTTP 201 and Oracle IDs; do not
fabricate live events. A naturally occurring full shift validates the intervals.
If no genuine punch has occurred, report deployment separately from transmission.
