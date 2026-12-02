# Oracle Model B: independent Company Time and workstation activities

HR Path confirmed on 1–2 December 2026 that DEV2 accepts independent,
overlapping Company Time and workstation intervals.  The derived route remains
disabled by default; this document records the contract implemented after PR
#55, not an authorization to activate it.

## Domains

- `COMPANY` is created only from authoritative factory perimeter movements.
  Its payload has `PayrollTimeType: Company Time ES` and deliberately omits
  `WORK_AREA`, `MACHINE`, and `CELL` for both directions.
- `WORKSTATION` is created only from BSS terminal actions.  It retains the
  activity attributes frozen when that activity opened.  At a transition it
  emits OUT before IN at the same source timestamp.

Each domain has its own ledger/message sequence and timestamp validation, so
a delayed SECURITY_DB movement cannot make a later workstation punch invalid.
Each message remains one immutable Oracle request using BADGE and the existing
`HUT_TCD_SUPP1_IN_2`/`HUT_TCD_SUPP1_OUT_2` supplier events.  Delivery ordering
is per factory, badge, and domain.

## Per-factory automatic closure

For ARGANDA under Model B, a factory EXIT never creates a cell TimeEvent or an
artificial workstation Oracle OUT, regardless of the auto-close setting or
which Oracle process/transmission domain is enabled. This applies when Model B
is selected by its reviewed mapping/runtime configuration or any activity or
transmission gate, before or after an employee stream is activated. The physical
factory exit is retained and any open workstation activity remains an explicit
monitoring/reconciliation exception. Other factory behavior continues to use
`factory_perimeter_settings.auto_cell_exit_enabled`.

The migration does not alter ARGANDA's live perimeter configuration.

## Activation safeguards

`ORACLE_ACTIVITY_ENABLED`, activity transmission, and factory-perimeter
integration remain independently default-off.  Stream activation still needs
an explicit timezone-aware cutover, mapping revision, canonical BADGE, and
legacy-queue reconciliation.  Enabling workstation delivery alone does not
enable Company Time delivery; it additionally needs reviewed Company Time
approval and the factory-perimeter integration process flag.

No historical source facts are scanned or replayed by this change.  Existing
legacy PENDING/RETRY/SENDING/UNKNOWN records remain for auditable disposition.
