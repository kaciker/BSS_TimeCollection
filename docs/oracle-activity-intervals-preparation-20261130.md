# Oracle activity interval preparation — 2026-11-30

**Scope:** offline preparation for draft PR #55 (`draft/oracle-activity-intervals-perimeter`). Production code, mappings, configuration, data and containers were not changed. All CT104 queries used `BEGIN READ ONLY` and `COMMIT`; no Oracle requests were sent. PR #55 remains Draft.

## Evidence and limits

The PR head inspected was `eab4d09d5b50c22d191812f66e800af6e601837f` (base `413efcafdd530a7a0b4c1132f18940271aa30ea4`). CT104 is `10.33.137.107`; production PostgreSQL schema currently has `time_events`, `transmission_attempts`, `factory_perimeter_events`, `factory_presence_projections`, and action/oracle catalogue tables. The 2026-11-27 UTC sample had 92 cell events, all SENT, and each one-event transmission attempt returned HTTP 201 for the representative checked events. Production currently records cell event deliveries, while the SECURITY_DB mirror and authoritative presence projection are separate; perimeter movements are not sent to Oracle by the existing worker.

There is no T&A/dashboard interval or productive-duration endpoint in this application/repository, and the project context provides no separate T&A database authorization. Consequently this is an event-stream replay and structural interval comparison only. We can assert that splitting an existing ENTER/EXIT at the same source times preserves the current event boundaries for already-mapped cell activities. We cannot truthfully claim parity with an external dashboard or payroll totals without its independently authorized/exported interval result.

## Production action inventory (read-only current DB)

All configured actions currently carry directional supplier events: ENTER rows use `HUT_TCD_SUPP1_IN_2`; EXIT rows use `HUT_TCD_SUPP1_OUT_2`. The `actions` table does not provide a semantic “activity vs end work vs physical exit” classifier. The following category comes only from the explicit action code, enabled state, parent/subaction hierarchy, and saved PayrollTimeType; blank values remain unresolved.

| Category | Current action codes / labels | Evidence and limits |
| --- | --- | --- |
| Productive activity mapping | `START_WORK` / Start work → `Workshop Entry ES` | This is the one active ENTER action with an explicitly mapped Workshop Entry type. Its business semantics are supported by code/config but still subject to HR confirmation. `Salida Taller` and `Salida directa - No cell envent` are deliberately not classified as productive merely because a productive PayrollTimeType is configured. |
| Non-productive payroll type configured | `NO_PRODUCTIVO`, `FORMACION`, `TRABAJO_FUERA_FABRICA`, `MEDICO`, `VIAJE_EMPRESA`, `EXAMENES`, `MUTUA_ACCIDENTE`, `COMITE_SEGURIDAD_SALUD`, `FORMACION_FUERA_JORNADA`, `HUELGA`, `ACOMPANAMIENTO_MEDICO` → `Non-productive time ES` | Current saved payroll type supports this classification for NO_PRODUCTIVO and sampled events. For the remaining actions, especially outside-factory, outside-workday, and labor-status cases, temporary interval semantics remain unconfirmed. |
| Breaks | `BOCADILLO`, `COMIDA` → `Break ES` | Configured visible children of `AUSENCIA SALINDA`; current type and labels support break classification. |
| Temporary factory absence candidates (unresolved) | `AUSENCIA SALINDA` parent plus children `MEDICO_EMPRESA`, `COMITE_EMPRESA`, `SALIDA_SINDICAL`, and `Salida Taller` | Parent has no PayrollTimeType and requires subaction; it is a menu group, not itself an interval. Children with blank types (`MEDICO_EMPRESA`, `COMITE_EMPRESA`) are unmapped; `SALIDA_SINDICAL` and `Salida Taller` have `Project Entry ES`, but the type alone does not establish temporary factory absence. Do not turn these into messages until classification and Oracle mapping are supplied. |
| End of work candidate | `END_WORK` → `Workshop Entry ES`; inactive hidden legacy `NO_WORK` is unmapped | END_WORK is explicitly named as terminal work end, but its same PayrollTimeType as productive work means it closes the current activity; it must not start a new activity. Confirm whether Oracle expects a final factory OUT separately. |
| Automatic cell exit | Configured factory setting `auto_exit_action_code = 'Salida directa - No cell envent'`; action is active, non-subaction EXIT, PayrollTimeType `Workshop Entry ES` | SECURITY_DB external factory EXIT may atomically create a linked cell `TimeEvent`; linked perimeter row is `auto_cell_exit_event_id`. Treat it as an automatic activity closure, not proof that its productive payroll type should open a new activity. The link must prevent duplicate closure. |
| Factory entrance/exit | Perimeter role events in `factory_perimeter_events`, direction `ENTER`/`EXIT`; CT104 ARGANDA setting enabled with `badge_source=EXTERNAL`. Inactive `FACTORY_EXIT` action is a cell action group, not the external perimeter. | External source is `SQLSERVER_SECURITY_DB` and identity may be null/unresolved. Inbound perimeter PayrollTimeType and attributes are not present in the production action table; no mapping is available. |

Inactive legacy action rows observed: `BREAK`, `MEDICAL`, `PERSONAL_MATTERS`, `LEGAL_MATTERS`, `NO_WORK`; these are not current scan choices. Do not confuse inactive legacy `MEDICAL` with active `MEDICO`. Current visible configured rows include the action list above, but “active/visible” is still not sufficient evidence for Oracle semantics.

## Source chronology and provenance

1. Local cell facts are `time_events`; source time is `event_datetime` with `event_timezone`, identity is frozen (`person_id`, badge, source/person/credential fields), structural Oracle values are frozen on the event, and the action mapping is snapshotted. Physical ENTER/EXIT currently gives T&A worker state; its selection orders `event_datetime, created_at, id` descending.
2. SECURITY_DB events are replicated to `factory_perimeter_events` by source transaction/log. Keep `source_event_datetime` (raw source), `event_datetime`, `effective_event_datetime`, clock offset/correction flags and source IDs. Current ARGANDA correction is disabled (`0` minutes); sampled corrected/effective timestamps equalled event timestamps. Current-presence projections are a derived view and cannot replace the source movements for event generation.
3. For an external factory EXIT, sync may create an automatic cell EXIT before persisting the perimeter row, linked by `auto_cell_exit_event_id`; they can have the same timestamp. Treat the linked cell EXIT as the closure that occurs immediately before company EXIT, and process the perimeter event as a separate company boundary once. If sync imports late history it may create no auto-exit (`only if source timestamp <= now`); never synthesize a historical cell event during planner replay.
4. Order by canonical employee + factory + effective event instant, then an explicit same-instant precedence: linked cell closure before company EXIT; company ENTER before first cell activity only when source timestamps support this; preserve source causality using link and source transaction IDs. `created_at`/UUID are deterministic tie breakers, not business chronology. If two unrelated source events have equal times and no source ordering/link, quarantine for review rather than guess.
5. A corrected effective timestamp can move a perimeter fact before already planned/delivered cell facts. Therefore a correction after delivery is a reconciliation incident, not an in-place reorder/retry. Hold stream delivery until its source watermark is complete; retain source and corrected values for audit. Unresolved identity, missing company entry, absent mapping, timestamp inversion or source gap means no invented opening/closing event.

## November 27, 2026 offline production replay

Sample window was UTC calendar day `[2026-11-27, 2026-11-28)`. Production SELECTs used read-only transactions. Four complete day streams were selected from active POC cells: employee 2946 (P24 GVTI, T0008), 1596 (P24 GVTI, T0008), 1861 (P24 GVTD, T0007), and 1627 (P24 GVD D, T0010). Other examined streams included shift work crossing UTC midnight and noisy perimeter events; not used as “complete simple” examples. Employees are represented by production Person ID; actual Oracle payload reporter remains BADGE per the confirmed final contract.

| Employee | Current local cell actions in time | Existing transmitted Oracle events | Proposed interval pairs (under assumptions) |
| --- | --- | --- | --- |
| 2946 | 06:42 START_WORK; 08:20 NO_PRODUCTIVO; 08:30 START_WORK; 09:29 NO_PRODUCTIVO; 09:29:14 START_WORK; 10:13 BOCADILLO; 10:30 START_WORK; 14:35:40 automatic EXIT | 8/8 SENT; each checked event has 1 attempt, HTTP 201, persisted Oracle request/event IDs. Perimeter ENTER 06:25:50 and EXIT 14:35:40; EXIT linked to the last cell event. | Company IN 06:25:50; work IN 06:42; work OUT + nonproductive IN 08:20; nonproductive OUT + work IN 08:30; work OUT + nonproductive IN 09:29; nonproductive OUT + work IN 09:29:14; work OUT + break IN 10:13; break OUT + work IN 10:30; work OUT then company OUT 14:35:40. |
| 1596 | 06:23 START_WORK; 08:20 NO_PRODUCTIVO; 08:30 START_WORK; 10:13 BOCADILLO; 10:30 START_WORK; 14:33:27 automatic EXIT | 6/6 SENT; external ENTER 05:56:09, EXIT 14:33:27 linked to cell exit. | Company IN 05:56:09; pairs at each listed action transition; final work OUT then company OUT 14:33:27. |
| 1861 | 06:32 START_WORK; 08:24 NO_PRODUCTIVO; 08:34 START_WORK; 10:06 BOCADILLO; 10:26 START_WORK; 14:33:30 automatic EXIT | 6/6 SENT; external ENTER 06:10:42, EXIT 14:33:30 linked to cell exit. | Company IN 06:10:42; pairs at each listed action transition; final work OUT then company OUT 14:33:30. |
| 1627 | 06:27 START_WORK; 09:00 NO_PRODUCTIVO; 09:09 START_WORK; 10:32 BOCADILLO; 10:51 START_WORK; 14:30 END_WORK | 6/6 SENT; perimeter ENTER 06:21:56 and EXIT 14:36:06, not linked to an auto-exit. | Company IN 06:21:56; work/nonproductive/break transitions at their captured times; END_WORK produces work OUT 14:30; company OUT 14:36:06 only if HR confirms separate overlapping perimeter interval is allowed. Gap is 6m01s with employee present at factory but no local activity. |

### Before/after sequence — employee 2946

All times UTC on 2026-11-27. Existing is the actual recorded event/delivery. Proposed entries are isolated derived messages; paired messages at a boundary share the source timestamp and preserve the shown order.

| Time | Existing action/event | Proposed direction + interval |
| --- | --- | --- |
| 06:25:50 | SECURITY_DB ENTER (not currently sent) | IN company presence |
| 06:42:21.841654 | START_WORK, SENT | IN Workshop Entry ES |
| 08:20:57.791341 | NO_PRODUCTIVO, SENT | OUT Workshop Entry ES; IN Non-productive time ES |
| 08:30:20.960111 | START_WORK, SENT | OUT Non-productive time ES; IN Workshop Entry ES |
| 09:29:01.588140 | NO_PRODUCTIVO, SENT | OUT Workshop Entry ES; IN Non-productive time ES |
| 09:29:14.072096 | START_WORK, SENT | OUT Non-productive time ES; IN Workshop Entry ES |
| 10:13:49.690885 | BOCADILLO, SENT | OUT Workshop Entry ES; IN Break ES |
| 10:30:13.494893 | START_WORK, SENT | OUT Break ES; IN Workshop Entry ES |
| 14:35:40 | Automatic cell EXIT + linked SECURITY_DB EXIT | OUT Workshop Entry ES; OUT company presence |

The four complete sample employees above have this same alternation pattern, with their own captured timestamps/types. Employee 1627 differs at END_WORK and an unlinked company exit six minutes later. This is boundary equivalence only; productive-duration parity with an external dashboard is not established.

For 2946, before sequence in compact form is `E company 06:25:50; cell E 06:42; cell X 08:20; E 08:30; X 09:29; E 09:29:14; X 10:13; E 10:30; linked cell X/company X 14:35:40`. The derived sequence retains those instants and closes each previous mapped interval before opening the next; individual IN/OUT messages share transition timestamps, ordered by per-stream ordinal. Current Oracle transmissions are these one-sided original cell facts only; perimeter facts have not been transmitted by the existing application path.

**Structural parity result:** for activity boundaries whose PayrollTimeType is mapped (START_WORK, NO_PRODUCTIVO, BOCADILLO, END_WORK), derived pairs use the exact local captured timestamps and type. Pairing each existing ENTER to the next EXIT reconstructs the same local state segments, without changing source facts. Final productive minutes/T&A dashboard parity is **not established** because the dashboard source/result was unavailable. `Salida directa...` is mapped as `Workshop Entry ES` but is an automatic factory-exit closure; treat it as closure, not a new productive interval. In production sample 2946, the last productive interval ends at the linked exit 14:35:40; 1627 exposes the END_WORK/perimeter gap above.

### Missing, ambiguous, late, inconsistent sources

- On the full 2026-11-27 UTC date: 92 `time_events`, 92 SENT, 0 non-SENT, 0 with attempt_count other than 1. 1,114 perimeter rows by effective time: all SECURITY_DB mirrored; 10 linked to cell exits; 38 source rows used fallback `source_log_id=-1`; 0 had correction pending. These totals include many non-POC employees and should not be mistaken for unique employee arrivals.
- Selected representative records have all local cell facts sent. The 2946 and 1596/1861 linked exits have equal effective timestamp and cell timestamp, so linkage resolves the same-time precedence. 1627 has independent perimeter exit 6m01s after END_WORK. This is representable only if HR approves independent company occupancy events.
- Employee 16178 was intentionally excluded: 7 perimeter movements in day, including rapid ENTER/EXIT/ENTER at 14:23:25–14:23:33 plus repeated 22:37–22:39 after its cell `END_WORK` at 22:30. Two of its seven rows have `source_log_id=-1`; the broader effective UTC date has 38 such rows. Do not mechanically classify every perimeter read as a genuine company boundary; physical read dedupe/reversal and identity must be reviewed. This is a concrete quarantine fixture.
- The complete UTC day also mixes night, morning, and afternoon shifts. UTC-date grouping is not a business shift boundary. Use factory local timezone and an approved shift calendar for a broad simulation/cutover.
- Employee 2946 has repeated NO_PRODUCTIVO entries separated by only 12.48 seconds and a START_WORK 12.48 seconds later (09:29:01.588 and 09:29:14.072). Preserve actual times; do not coalesce. Check event ordering and clock/device semantics with operations.
- POC cell mapping is incomplete in existing structure catalogue: current P24 lines have Oracle Work Area/Machine/Cell values; generic TP1 and GV D34 lack one or more frozen Oracle codes. Do not derive missing Oracle attributes from labels.
- Current action IDs with blank PayrollTimeType will fail closed for message construction. The planner needs a quarantine reason for each unknown, not a fallback type.
- External source correction is currently disabled, so this sample validates equal source/effective timestamps only. A separate test fixture is still needed for corrected-order inversion and event arrival after watermark.

## PR #55 planner review and isolated correction

Current tests prove synthetic happy paths and several rejection cases, but not production adapter behavior. Specifically missing: duplicate-fact idempotency across transactions, equal-time linked ordering, multi-source timeline merge, delayed/corrected event quarantine, unresolved badge/identity handling, actual database transaction/outbox behavior, independent delivery attempts/partial failure, and dashboard comparison. PR #55 initially hashed factory, badge, boundary, source fact ID and ordinal, making identity depend on classification and not distinguishing source namespaces. The isolated planner now hashes factory + badge + source namespace + source-fact ID + ordinal. The outbox must also persist source namespace in its unique key and immutable payload.

A further state issue: `State.inside_cell` conflates “inside a physical cell” with whether any temporary reason activity is open; `CELL_OUT(next_activity=BREAK)` closes the cell flag while keeping activity; the next `CELL_IN` works, but there is no explicit activity transition type or source action classification. Keep it an offline primitive; implement a normalized source adapter before any production wiring.

## Minimum safe data/API/worker/UI design

Keep source ledgers untouched: `time_events` and `factory_perimeter_events` remain the immutable capture/provenance records. Add two focused tables:

1. `oracle_activity_streams`: `(factory_code, canonical_person_key)` unique; last committed source watermark/sequence, activity+company state snapshot, mapping revision, updated time, blocked reason. Canonical person key is Person ID internally; payload reporter remains frozen BADGE value. Persist state only as a replay cache; source facts remain authoritative.
2. `oracle_activity_outbox`: UUID PK; unique `(source_system, source_fact_id, derived_ordinal)`; source fact FK/reference, factory/person/badge, effective timestamp, stream sequence, IN/OUT direction, PayrollTimeType/attributes, supplier code/sourceId/requestNumber, JSON payload and payload hash frozen at planning, per-message delivery state/times/attempt count/next attempt/last attempt, Oracle request/event IDs and mapping revision. Add `oracle_activity_attempts` (or reuse `transmission_attempts` with generalized nullable source relationship) for each message; do not overload current `event_id` FK with synthetic TimeEvent rows. Preserve `UNKNOWN` semantics and never retry ambiguous writes until reconciled.

Planning transaction: obtain per-factory/person advisory lock; load source facts up to a source completeness watermark from both local and SECURITY_DB mirror; dedupe by source namespace + external transaction/log ID, and use `auto_cell_exit_event_id` only to order/link the already-existing cell fact. Resolve canonical Person ID and BADGE snapshot; verify timestamps/codes/attributes/catalogue. Recompute affected not-yet-sent sequence; if a late/corrected fact would alter a delivered or in-flight predecessor, block stream for manual reconciliation. Insert all derived requests and advance stream state atomically. Unique constraints make reprocessing source rows a no-op.

Delivery: one worker claims only the lowest sequence for each employee stream, using `FOR UPDATE SKIP LOCKED`; a RETRY may retry with the same stable request number only under confirmed Oracle idempotency policy. A REJECTED or UNKNOWN predecessor blocks subsequent messages to preserve strict chronology. Each derived message has separate status/attempt row and response IDs; successful sibling messages do not imply the whole source fact succeeded. Keep the old worker on `time_events` during shadow mode; feature flag must ensure exactly one path sends after cutover. No source event is marked delivered just because all/some derivatives exist.

External perimeter sync remains read-only with respect to Oracle, but its mirrored source movements feed planning. Health must expose last successful source cursor/watermark, lag, pending/quarantined count and last error by factory. Monitoring should add a separate derived-message/outbox view (payload preview, source links, stream sequence, attempt history, block reason) without presenting derivatives as physical scans. Admin configuration should use existing action and Oracle catalogue tables plus explicit effective date/mapping revision; never infer action classes from labels. Keep API read-only for diagnostics until approved; no public capture contract change is needed in preparation. UI adds an isolated “Derived Oracle activity” section beside, not mixed into, physical event history.

## Regression fixtures and execution

Added `backend/tests/fixtures/oracle_activity/production_20261127_selected.json`: selected action/perimeter timestamps and codes use a bounded replay fixture; no names, credentials, badge/reader/card values, source transaction keys, database UUIDs, or Oracle request IDs. It retains the explicitly requested Person ID 2946 plus representative Person IDs and source log IDs, along with the 16178 quarantine sequence. `test_oracle_activity_planner.py` verifies fixture interval alternation, derived timestamp preservation, BADGE payload type, planner execution with synthetic company mapping, quarantine annotation, and source namespace ID separation. These tests are offline and do not access PostgreSQL or Oracle.

## Exact questions for HR Path

1. Confirm directional codes `HUT_TCD_SUPP1_IN_2` and `_OUT_2` are accepted for every activity boundary under the separate-message contract, and confirm the required request `sourceId` and one-event request shape.
2. What exact PayrollTimeType and attributes (including WORK_AREA/MACHINE/CELL) identify company presence IN and OUT? Are those events allowed to overlap cell work and break intervals?
3. Does company OUT require a currently open company IN for each employee/factory? Are fast repeated entrance/exit reads reversals/deduped source signals or distinct business movements?
4. For each current action code, confirm whether it starts a temporary Oracle interval, closes activity and ends work, or is only a menu category. In particular classify `Salida Taller`, `Salida directa - No cell envent`, `MEDICO_EMPRESA`, `COMITE_EMPRESA`, `SALIDA_SINDICAL`, `FORMACION_FUERA_JORNADA`, `TRABAJO_FUERA_FABRICA`, and hidden/inactive legacy rows.
5. Confirm PayrollTimeType values on both IN and OUT must match the activity interval and confirm that structure attributes on OUT must match the originally opened activity despite subsequent mapping edits.
6. Are requestNumber duplicates idempotent across retries? What API lookup/reconciliation method identifies an event after HTTP timeout or 5xx when the response is ambiguous?
7. Confirm timestamp timezone/precision and order semantics for separate requests with identical `eventDateTime`; is per-employee request receipt order sufficient, or is there a sequence attribute/field?
8. Can HR Path provide a test tenant/callback contract and a test employee identity so independent HTTP attempts/partial failure can be validated without production records?
9. Confirm final reporter contract remains BADGE and the exact badge value source for both cell and SECURITY_DB perimeter movements.

## Release and cutover plan

1. Keep PR #55 Draft; no image build, merge, production migration/configuration change, container restart or Oracle request as part of preparation.
2. Complete read-only sample and offline regression. Obtain written HR Path answers plus business/operations approval of action classifications, active POC cell catalogue mappings, shift calendar, source clock correction policy, perimeter dedupe, and watermark.
3. Implement outbox/migration and source adapters behind an OFF-by-default feature flag. Add isolated PostgreSQL tests, replay/partial failure/timeout ambiguity tests, mocked Oracle contract tests, and shadow-only generated payload comparison. Keep legacy sender unchanged and prevent dual sends.
4. Run a larger de-identified shadow replay against authorized T&A dashboard exports and SECURITY_DB completeness watermark. Reconcile all exceptions; no historical Oracle sends.
5. After separate deployment approval, choose a reconciled factory-local shift boundary. Snapshot and verify existing pending/sending/unknown status plus Oracle state. Hold/disable legacy delivery at the boundary without deleting or rewriting old queue rows. Start new streams only from confirmed perimeter entry; quarantine employees whose state is unknown. Preserve BADGE and the active ODBC/Oracle release artifact.
6. Enable one new sender for a small approved cohort with per-message strict order, watch API health, queue lag, UNKNOWN/REJECTED, payload mappings and Oracle IDs; pause immediately on mismatch. Expand only after HR and T&A parity evidence. Rollback is feature flag OFF and resume only the legacy route for new captures after reconciling sent/open intervals; never resend old or ambiguous rows automatically.

## Reproduce the offline preparation test

From repository root: `cd backend && python -m pytest -q tests/test_oracle_activity_planner.py`. This test is isolated and makes no network calls. The production sample SQL evidence was collected read-only on CT104 on 2026-11-30; query templates and aggregate counts are embedded above. No simulation was transmitted.
