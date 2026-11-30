# Draft: Oracle activity intervals and company perimeter

Status: **proposal with executable transition planner; NOT deployable or approved for live delivery.**
HR Path confirmed that Oracle will not infer missing IN/OUT boundaries. Hutchinson prefers separate IN and OUT for each activity. For preparation, assume the existing directional supplier codes can be reused and company perimeter entry/exit must also be delivered. These assumptions still require confirmation. No exact production company payroll type or attribute mapping has been supplied.

## Semantics

Maintain two independent state dimensions per factory and canonical employee badge:
- Company presence (company IN / company OUT).
- Active activity, including frozen PayrollTimeType and structure. Cell presence is separate from the active reason interval.

A worker continues to perform the same physical scans. The existing local facts and T&A productive intervals must not change.

| Source fact | Ordered Oracle requests |
| --- | --- |
| Company entry | IN company |
| First cell entry | IN configured work activity |
| Cell exit for break/non-productive reason | OUT current work activity; IN selected reason |
| Return to cell | OUT previous reason; IN new cell activity |
| End work (explicit terminal action) | OUT current activity, no new reason |
| Company exit | OUT any remaining open activity, then OUT company |

The outgoing interval retains its original structure and payroll type; the incoming activity uses its approved mapping. The company type and attributes are explicit contract inputs, never invented from cell data. Classify each exit action explicitly as opening a reason interval or ending work. Do not decide this by label or by all EXIT actions indiscriminately. Company events may overlap work and breaks; HR Path must confirm the mapping permits this.

## Executable preparation included

The pure oracle_activity_planner module accepts source facts and reconciled state, produces stable independent request numbers with ordered individual timeEvents requests, preserves BADGE and the exact source timestamp, rejects missing/inconsistent state, and does not write to the database or send requests. Tests cover full days, breaks, non-productive periods, different cells, coupled perimeter exits, missing company entry, late events, and deterministic IDs. This module is intentionally not called by the live application.

## Required before marking ready for review or deployment

1. Obtain HR Path's exact perimeter PayrollTimeType and attribute requirements, approved classification for all exit actions, whether factory presence is an overlapping interval, and directional code confirmation. Use actual configured catalogue values; no invented mappings.
2. Add a separate durable Oracle outbox and source-fact ledger, preserving local TimeEvent and FactoryPerimeterEvent rows. Unique source type/source ID and ordinal; immutable payload per message; unique request number; independent attempt and Oracle request/event IDs; explicit source relationships and factory/employee stream sequence. Plan state and outbox transactionally with per-stream locking. Duplicate source facts must be idempotent by ledger, not by replaying the planner.
3. Wire both local and external SECURITY_DB perimeter facts (not the current-presence projection). Deduplicate source transactions; freeze canonical identity. External events may arrive late, be reconciled, or share timestamps with auto-cell exits. Define a safe source ordering/watermark and explicit late-event quarantine; process linked auto-cell EXIT before company EXIT, no double closure. Do not infer or emit a missing company entry. Preserve clock correction provenance and hold unresolved identity/time.
4. Use existing transport classification and credentials with independent message attempts. Enforce strict per-stream order across retries, rejected or UNKNOWN predecessors; never retry ambiguity automatically. Preserve worker allowlist/cutoff semantics and guard all alternate send paths. Expose generated requests, aggregate event status and per-message recorded attempts in monitoring; do not count derived events as physical punches. No synthetic production punches.
5. Define an explicit future cutover, ideally at a reconciled shift boundary. Keep all previous PERSON and BADGE transmissions, old pending rows and audit records untouched; no automatic historical backfill, no mid-shift opening guesses. Verify current local/Oracle states before activation. Test atomic planning, crash recovery, partial delivery, ordering, retry and cutover using isolated PostgreSQL and mocked Oracle.
6. Build candidate from the approved branch through BuildIm/Harbor after fixing the existing authorization issue. Validate actual production host 10.33.137.107 and preserve the already deployed BADGE hotfix until a replacement image contains it. No merge, production deployment or Oracle send until approval.

## Worked example (synthetic)
Company IN at 07:30, work IN at 07:42, work OUT and Break IN at 11:13, Break OUT and work IN at 11:30, work OUT at 15:30, company OUT at 15:40. Each interval has the same type on both boundaries. The company mapping in unit tests is synthetic, not an Oracle production value.
