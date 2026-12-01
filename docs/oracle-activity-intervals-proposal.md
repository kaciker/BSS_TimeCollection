# Draft: Oracle activity intervals and company perimeter

Status: **implemented behind default-off activation; not approved for live delivery.**
HR Path confirmed on 2026-12-01 that Oracle will not infer missing IN/OUT boundaries and Hutchinson prefers separate IN and OUT requests for each activity. The November 27 sample is now an executable seven-punch acceptance test. HR Path confirmed direction-specific supplier codes remain required. Company perimeter transmission remains disabled pending an explicit company PayrollTimeType/attribute mapping and classification sign-off. No missing mapping is inferred.

## Implementation and validation record — 2026-12-01

The separate source ledger, per-stream state, immutable one-event outbox, append-only attempt history, independent legacy/derived delivery filters, action classification field, default-off worker gates, and linked physical-event monitoring are implemented. Factory perimeter transmission is prohibited by planner validation and a database check; perimeter capture and automatic cell exits remain on their existing local path. Activation starts only at an explicit reconciled boundary, refuses unresolved legacy queues and existing derived history, and never arms transmission. Stale in-flight derived requests become UNKNOWN and are not replayed.

Validation on the PR branch: the existing November 27 fixture produced exactly 13 Oracle messages from seven punches, with the expected activity types and same-time OUT-before-IN transition pairs. Backend regressions: 374 passed, 9 skipped. Frontend regressions: 76 passed; TypeScript/Vite production bundle and required-asset verification passed. SQLite persistence and mocked transport tests cover duplicate prevention, partial message outcomes, retries, restart recovery and ambiguous results. The opt-in PostgreSQL integration test covers concurrent source submissions and concurrent claims over independent connections. The environment did not expose an isolated PostgreSQL test database, so this PostgreSQL test and PostgreSQL-backed existing tests were skipped. No production duration comparison, database, image, deployment, or Oracle transmission was performed.

PR #55 remains Draft. Follow-up PR revision and CI evidence are tracked with the draft; production activation and any new integration remain explicitly disabled.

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

## Durable integration

The `oracle_activity_sources`, `oracle_activity_states`, `oracle_activity_messages`, `oracle_activity_attempts`, and singleton settings tables persist the independent source ledger, stream transition state, frozen JSON payload/hash and contract revision, request status, transmission attempts, full Oracle response, and Oracle identifiers. The default row is disabled and a database constraint permanently rejects factory-perimeter transmission. Planning writes source, state, and outbox atomically under a PostgreSQL stream advisory lock. Unique constraints make duplicate physical source delivery a no-op. Messages use one requestNumber and one `timeEvents` item each; retry reuses the frozen payload and request ID. UNKNOWN/rejected predecessors block later stream messages.

## Required before marking ready for review or deployment

1. Obtain HR Path's exact perimeter PayrollTimeType and attribute requirements, approved classification for all exit actions, whether factory presence is an overlapping interval, and directional code confirmation. Use actual configured catalogue values; no invented mappings.
2. Schema migration 0028 adds a distinct source ledger/outbox/attempt store; existing event and attempt rows remain untouched. Runtime activation is separate from migration and remains OFF.
3. Derived perimeter planning is intentionally not wired: factory perimeter transmission is hard-disabled. Existing perimeter capture, mirrored history, reconciliation, and automatic cell exits are unchanged. A later separately approved phase must add a complete-source watermark before company presence can enter this outbox.
4. The separate worker uses existing Oracle credentials and response classification; persists each attempt independently and never retries an ambiguous response. Legacy delivery continues to use only `time_events`. Monitoring shows the original punch and its linked derived messages/payloads/attempts/Oracle IDs in a separate section.
5. The future activation operation requires an explicit effective timestamp and mapping revision, refuses existing legacy/new mixed streams, preserves all queues/attempts and never plans events before the timestamp. It does not create events for historical state. Disable transmission remains immediate and reversible. Isolated PostgreSQL and mock-transport tests cover concurrency, retries, partial delivery, restarts and ambiguous responses.
6. Keep PR #55 in Draft. This task performs no image build, publication, merge, deployment, production database/configuration change, Oracle request or activation.

## November 27 acceptance
The existing selected fixture is replayed in chronological order using synthetic badges and explicitly synthetic company mappings. For Dominik’s seven physical punches the planner must create exactly thirteen messages. Each transition emits OUT before IN at the exact same timestamp, with the closing activity’s PayrollTimeType/context on OUT and the opening activity’s configured values on IN. The test never inserts into a production database or invokes an Oracle network client.
