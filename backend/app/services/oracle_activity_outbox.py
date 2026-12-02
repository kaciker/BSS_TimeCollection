"""Transactional, opt-in planner and ordered delivery for derived Oracle messages.

This module is deliberately separate from local T&A capture and legacy Oracle
TimeEvent delivery. Producers may submit only newly captured, reconciled facts.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.integrations.oracle.client import OracleClient
from app.models.oracle_activity import (
    OracleActivityAdminConfig, OracleActivityAttempt, OracleActivityAudit, OracleActivityEligibility, OracleActivityLegacyDisposition, OracleActivityMessage,
    OracleActivitySettings, OracleActivitySource, OracleActivityState,
)
from app.services.oracle_activity_planner import Activity, Contract, ContractError, Fact, State, plan_transition


def _lock_stream(db: Session, factory: str, badge: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(f"oracle-activity:{factory}:{badge}".encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _state(value: dict) -> State:
    raw = dict(value or {})
    activity = raw.get("activity")
    if activity:
        raw["activity"] = Activity(**activity)
    for key in ("last_at", "company_last_at"):
        if raw.get(key):
            raw[key] = datetime.fromisoformat(raw[key])
            if raw[key].tzinfo is None:
                raw[key] = raw[key].replace(tzinfo=timezone.utc)
    return State(**raw)


def _state_json(value: State) -> dict:
    return {
        "factory": value.factory, "badge": value.badge,
        "inside_company": value.inside_company, "inside_cell": value.inside_cell,
        "activity": ({"payroll_type": value.activity.payroll_type, "work_area": value.activity.work_area,
                      "machine": value.activity.machine, "cell": value.activity.cell} if value.activity else None),
        "last_at": value.last_at.isoformat() if value.last_at else None,
        "company_last_at": value.company_last_at.isoformat() if value.company_last_at else None,
    }


def plan_source_fact(db: Session, fact: Fact, contract: Contract, *, mapping_revision: str,
                     source_payload: dict, cutover_after: datetime | None = None,
                     physical_event_id: str | None = None,
                     physical_perimeter_event_id: str | None = None,
                     automatic: bool = False) -> tuple[OracleActivitySource, bool]:
    """Atomically dedupe a new source fact, advance its stream and freeze requests.

    Equal timestamps are accepted only in caller-supplied deterministic source
    order. Producers must pass a completeness watermark before invoking this
    operation; historical rows are never scanned or replayed here.
    """
    if not mapping_revision or len(mapping_revision) > 80:
        raise ContractError("A bounded mapping revision is required")
    if cutover_after is None:
        raise ContractError("An explicit cutover watermark is required")
    if cutover_after.tzinfo is None or cutover_after.utcoffset() is None:
        # SQLite drops timezone metadata on round trips; production PostgreSQL
        # retains it. Persisted values are UTC by contract in either backend.
        cutover_after = cutover_after.replace(tzinfo=timezone.utc)
    if fact.at <= cutover_after:
        raise ContractError("Source fact is at or before the explicit cutover")
    _lock_stream(db, fact.factory, fact.badge)
    duplicate = db.scalar(select(OracleActivitySource).where(
        OracleActivitySource.factory_code == fact.factory, OracleActivitySource.badge == fact.badge,
        OracleActivitySource.source_type == fact.source_type, OracleActivitySource.source_id == fact.source_id,
    ))
    if duplicate is not None:
        return duplicate, False
    stream = db.scalar(select(OracleActivityState).where(
        OracleActivityState.factory_code == fact.factory, OracleActivityState.badge == fact.badge,
    ).with_for_update())
    if stream is None:
        raise ContractError("No explicitly activated derived stream exists")
    is_company = fact.boundary.name.startswith("COMPANY_")
    control = db.get(OracleActivitySettings, 1)
    admin_config = db.get(OracleActivityAdminConfig, 1)
    domain_active = stream.company_active if is_company else stream.workstation_active
    if (stream.active_contract != "DERIVED" or not domain_active or control is None or not control.enabled
            or (not automatic and (admin_config is None or admin_config.mapping_revision != mapping_revision))
            or control.mapping_revision != mapping_revision):
        raise ContractError("Stream is not explicitly cut over to the derived contract")
    if stream.company_blocked_reason if is_company else stream.workstation_blocked_reason:
        raise ContractError("Stream is blocked for reconciliation")
    persisted_cutover = stream.cutover_after
    if persisted_cutover is not None and persisted_cutover.tzinfo is None:
        persisted_cutover = persisted_cutover.replace(tzinfo=timezone.utc)
    if persisted_cutover is None or fact.at <= persisted_cutover:
        raise ContractError("Source fact is at or before the persisted cutover watermark")
    previous = _state(stream.state_json)
    new_state, planned = plan_transition(previous, fact, contract, prospective=automatic)
    source_domain = "COMPANY" if is_company else "WORKSTATION"
    source = OracleActivitySource(
        factory_code=fact.factory, badge=fact.badge, source_type=fact.source_type,
        source_id=fact.source_id, source_at=fact.at, source_payload=source_payload,
        domain=source_domain, mapping_revision=mapping_revision,
        sequence=(db.scalar(select(OracleActivitySource.sequence).where(OracleActivitySource.factory_code == fact.factory, OracleActivitySource.badge == fact.badge, OracleActivitySource.domain == source_domain).order_by(OracleActivitySource.sequence.desc()).limit(1)) or 0) + 1,
        planning_status="PLANNED" if planned else "NOOP",
        block_reason=("No matching Oracle opening boundary or repeated IN" if automatic and not planned else None),
    )
    db.add(source)
    db.flush()
    # Production SessionLocal has autoflush=False. Allocate the pair's
    # sequence once, so OUT and IN cannot get the same sequence number.
    last_sequence = db.scalar(select(OracleActivityMessage.sequence).where(
        OracleActivityMessage.factory_code == fact.factory,
        OracleActivityMessage.badge == fact.badge,
        OracleActivityMessage.domain == source_domain,
    ).order_by(OracleActivityMessage.sequence.desc()).limit(1)) or 0
    for offset, item in enumerate(planned):
        payload = item.payload()
        frozen = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        db.add(OracleActivityMessage(
            source_id=source.id, ordinal=item.ordinal, request_number=item.request_number,
            physical_event_id=physical_event_id, physical_perimeter_event_id=physical_perimeter_event_id,
            domain=item.domain,
            sequence=last_sequence + offset + 1, factory_code=fact.factory, badge=fact.badge,
            event_at=item.at, direction=item.direction, payload=payload,
            payload_sha256=hashlib.sha256(frozen).hexdigest(), mapping_revision=mapping_revision,
            delivery_status="PENDING", attempt_count=0,
        ))
    stream.state_json = _state_json(new_state)
    stream.last_at = fact.at
    stream.next_sequence += len(planned)
    stream.next_source_sequence += 1
    db.flush()
    return source, True


def activate_stream(db: Session, factory: str, badge: str, *, effective_after: datetime,
                    mapping_revision: str, reconciled: bool, workstation: bool = True,
                    company: bool = False) -> OracleActivityState:
    """Start a fresh stream after a verified boundary; preserve legacy queue rows."""
    if not reconciled or effective_after.tzinfo is None or not mapping_revision or not (workstation or company):
        raise ContractError("Explicitly reconciled state, timezone boundary, and mapping revision are required")
    _lock_stream(db, factory, badge)
    settings_row = db.scalar(select(OracleActivitySettings).where(OracleActivitySettings.id == 1).with_for_update())
    if settings_row is not None and settings_row.enabled:
        if settings_row.mapping_revision != mapping_revision:
            raise ContractError("All streams must share one reviewed cutover and mapping revision")
    stream = db.scalar(select(OracleActivityState).where(
        OracleActivityState.factory_code == factory, OracleActivityState.badge == badge,
    ).with_for_update())
    if stream and stream.active_contract == "DERIVED":
        raise ContractError("Stream is already on the derived contract")
    if settings_row is not None and settings_row.enabled:
        configured_cutover = settings_row.cutover_after
        if configured_cutover is not None and configured_cutover.tzinfo is None:
            configured_cutover = configured_cutover.replace(tzinfo=timezone.utc)
        if configured_cutover != effective_after:
            raise ContractError("All streams must share one reviewed cutover and mapping revision")
    if stream is not None:
        prior_sources = db.scalar(select(OracleActivitySource.id).where(
            OracleActivitySource.factory_code == factory, OracleActivitySource.badge == badge,
        ).limit(1))
        prior_messages = db.scalar(select(OracleActivityMessage.id).where(
            OracleActivityMessage.factory_code == factory, OracleActivityMessage.badge == badge,
        ).limit(1))
        if prior_sources or prior_messages:
            raise ContractError("A stream with derived history cannot be reset or reactivated")
    # Do not activate while an unresolved legacy queue exists for this badge.
    from app.models.time_event import TimeEvent
    disposition = select(OracleActivityLegacyDisposition.event_id).where(
        OracleActivityLegacyDisposition.disposition.in_(("EXCLUDED_TEST", "QUARANTINED_HISTORICAL")))
    legacy_pending = db.scalar(select(TimeEvent.id).where(
        TimeEvent.person_id == badge, TimeEvent.delivery_contract == "LEGACY",
        TimeEvent.delivery_status.in_(["PENDING", "RETRY", "SENDING", "UNKNOWN"]),
        ~TimeEvent.id.in_(disposition),
    ).limit(1))
    if legacy_pending:
        raise ContractError("Legacy delivery queue must be reconciled before cutover")
    if stream is None:
        stream = OracleActivityState(factory_code=factory, badge=badge, state_json=_state_json(State(factory, badge)),
            cutover_after=effective_after, next_sequence=1, next_source_sequence=1, active_contract="DERIVED")
        db.add(stream)
    else:
        stream.active_contract = "DERIVED"
        stream.cutover_after = effective_after
        state = _state(stream.state_json)
        if workstation:
            state = State(factory, badge, state.inside_company, state.activity, state.inside_cell,
                          effective_after, state.company_last_at)
        if company:
            state = State(factory, badge, state.inside_company, state.activity, state.inside_cell,
                          state.last_at, effective_after)
        stream.state_json = _state_json(state)
        stream.last_at = state.last_at
        stream.blocked_reason = None
        stream.company_blocked_reason = None
        stream.workstation_blocked_reason = None
    stream.workstation_active = workstation
    stream.company_active = company
    if settings_row is None:
        settings_row = OracleActivitySettings(id=1, enabled=False, transmission_enabled=False,
                                             perimeter_transmission_enabled=False)
        db.add(settings_row)
    settings_row.enabled = True
    settings_row.mapping_revision = mapping_revision
    settings_row.cutover_after = effective_after
    settings_row.activated_at = datetime.now(timezone.utc)
    # Activation prepares the new route but never enables Oracle transmission.
    settings_row.transmission_enabled = False
    settings_row.workstation_transmission_enabled = False
    settings_row.perimeter_transmission_enabled = False
    return stream


def enable_activity_transmission(db: Session, *, reviewed: bool, company_time_reviewed: bool = False) -> None:
    """Arm the sender only after a separately reviewed operational approval."""
    if not reviewed or not settings.oracle_activity_enabled:
        raise ContractError("Derived Oracle transmission remains disabled")
    row = db.scalar(select(OracleActivitySettings).where(OracleActivitySettings.id == 1).with_for_update())
    if row is None or not row.enabled or not row.mapping_revision:
        raise ContractError("An activated stream and frozen mapping revision are required")
    row.transmission_enabled = bool(reviewed and settings.oracle_activity_transmission_enabled)
    row.workstation_transmission_enabled = row.transmission_enabled
    # Company Time is an independent, separately reviewed source.  The
    # default preserves the PR #55 hold even when workstation delivery is
    # deliberately armed.
    row.perimeter_transmission_enabled = bool(company_time_reviewed and settings.oracle_activity_factory_perimeter_enabled)


def automatic_factory(factory: str) -> bool:
    configured = settings.oracle_activity_automatic_factory.strip()
    return bool(configured and configured == factory)


def automatic_terminal(db: Session, terminal) -> bool:
    """Use the existing Oracle structural configuration, not a second roster."""
    from app.services.oracle_catalogue import structure_mapping_errors
    if (not automatic_factory(terminal.factory_code or "DEFAULT")
            or terminal.terminal_role != "CELL"
            or not terminal.active or terminal.deleted_at is not None):
        return False
    line = terminal.project_line
    branch = line.subworkshop if line else None
    workshop = branch.workshop if branch else None
    if not (line and branch and workshop and line.active and branch.active and workshop.active):
        return False
    return not structure_mapping_errors(db, work_area=workshop.oracle_work_area_code,
        machine=branch.oracle_machine_code, cell=line.oracle_cell_code)


def _automatic_cutover() -> datetime:
    try:
        value = datetime.fromisoformat(settings.oracle_activity_automatic_cutover.replace("Z", "+00:00"))
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Missing timezone")
        return value
    except ValueError as exc:
        raise ContractError("Automatic Oracle scope requires one explicit timezone-aware cutover") from exc


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def automatic_control(db: Session):
    """Initialize global configuration once, never an employee roster."""
    cutoff = _automatic_cutover()
    if not settings.oracle_activity_automatic_factory.strip() or not settings.oracle_activity_enabled:
        raise ContractError("Automatic Oracle planning is disabled")
    control = db.get(OracleActivitySettings, 1)
    if control is None:
        # Only the first new source initializes the global configuration.
        _lock_stream(db, "GLOBAL", "automatic-control")
        control = db.get(OracleActivitySettings, 1)
        if control is None:
            control = OracleActivitySettings(
                id=1, enabled=True, mapping_revision="MODEL-B-AUTO-V1",
                cutover_after=cutoff, activated_at=datetime.now(timezone.utc),
                transmission_enabled=settings.oracle_activity_transmission_enabled,
                workstation_transmission_enabled=settings.oracle_activity_transmission_enabled,
                perimeter_transmission_enabled=(settings.oracle_activity_automatic_company
                                                and settings.oracle_activity_factory_perimeter_enabled),
            )
            db.add(control)
            db.flush()
    if control.cutover_after is not None:
        cutoff = max(cutoff, _aware(control.cutover_after))
    return control, cutoff


def automatic_stream(db: Session, factory: str, badge: str, at: datetime, domain: str):
    """Create only the minimal state needed by this new source; no roster or legacy scan."""
    if not automatic_factory(factory) or not badge:
        raise ContractError("Missing canonical identity or automatic factory scope")
    # Reject pre-cutover facts even before lazy initialization of global state.
    if _aware(at) <= _automatic_cutover():
        raise ContractError("Source before automatic Oracle cutover")
    control, cutoff = automatic_control(db)
    if not control.enabled or not control.mapping_revision:
        raise ContractError("Global Oracle activity configuration is disabled or incomplete")
    if _aware(at) <= cutoff:
        raise ContractError("Source before global Oracle cutover")
    _lock_stream(db, factory, badge)
    stream = db.scalar(select(OracleActivityState).where(
        OracleActivityState.factory_code == factory,
        OracleActivityState.badge == badge,
    ).with_for_update())
    if stream is None:
        stream = OracleActivityState(factory_code=factory, badge=badge,
            state_json=_state_json(State(factory, badge)), cutover_after=cutoff,
            active_contract="DERIVED", workstation_active=False, company_active=False,
            next_sequence=1, next_source_sequence=1)
        db.add(stream)
        db.flush()
    elif stream.active_contract != "DERIVED":
        if db.scalar(select(OracleActivityMessage.id).where(
            OracleActivityMessage.factory_code == factory, OracleActivityMessage.badge == badge
        ).limit(1)) is not None:
            raise ContractError("Existing derived delivery state cannot be reset")
        stream.active_contract = "DERIVED"
    if _aware(at) <= _aware(stream.cutover_after):
        raise ContractError("Source before existing stream cutover")
    # Old manually initialized presence is not an Oracle IN. Only reset an
    # unused domain; never reset an existing source, payload or delivery attempt.
    prior = db.scalar(select(OracleActivitySource.id).where(
        OracleActivitySource.factory_code == factory, OracleActivitySource.badge == badge,
        OracleActivitySource.domain == domain,
    ).limit(1))
    prior_message = db.scalar(select(OracleActivityMessage.id).where(
        OracleActivityMessage.factory_code == factory, OracleActivityMessage.badge == badge,
        OracleActivityMessage.domain == domain,
    ).limit(1))
    if prior is None and prior_message is None:
        value = _state_json(_state(stream.state_json)) if stream.state_json else _state_json(State(factory, badge))
        if domain == "COMPANY":
            value.update(inside_company=False, company_last_at=None)
            stream.company_blocked_reason = None
        else:
            value.update(inside_cell=False, activity=None, last_at=None)
            stream.workstation_blocked_reason = None
        stream.state_json = value
    if domain == "COMPANY":
        stream.company_active = True
    else:
        stream.workstation_active = True
    db.flush()
    return stream, control, cutoff


def _record_automatic_perimeter_error(db: Session, event, reason: str) -> None:
    db.add(OracleActivityAudit(action="AUTOMATIC_SOURCE_SKIPPED",
        actor="system:factory-perimeter", at=event.effective_event_datetime or event.event_datetime,
        detail={"factory_code": event.factory_code, "badge": event.person_id,
                "domain": "COMPANY", "perimeter_event_id": event.id, "reason": reason}))


def plan_automatic_perimeter_fact(db: Session, event) -> None:
    from app.models.oracle_catalogue import OraclePayrollTimeType
    from app.services.oracle_activity_planner import Boundary
    # Only real SECURITY_DB transactions; projections and synthetic events
    # must never become Oracle attendance.
    if event.source_system != "SQLSERVER_SECURITY_DB" or not event.source_transaction_id or not event.person_id:
        return
    at = event.effective_event_datetime or event.event_datetime
    try:
        payroll = db.get(OraclePayrollTimeType, "Company Time ES")
        if not payroll or not payroll.active:
            raise ContractError("Company Time ES is not active in the Oracle catalogue")
        stream, control, cutoff = automatic_stream(db, event.factory_code, event.person_id, at, "COMPANY")
        if event.direction == "EXIT" and _state(stream.state_json).activity is not None:
            _record_automatic_perimeter_error(db, event, "Factory OUT leaves workstation activity unchanged")
        boundary = Boundary.COMPANY_IN if event.direction == "ENTER" else Boundary.COMPANY_OUT
        plan_source_fact(db, Fact(str(event.id), event.factory_code, event.person_id, at,
            boundary, source_type=event.source_system), Contract("Company Time ES"),
            mapping_revision=control.mapping_revision, source_payload={"physical_perimeter_event_id": event.id,
                "source_system": event.source_system, "direction": event.direction, "event_at": at.isoformat()},
            cutover_after=cutoff, physical_perimeter_event_id=event.id, automatic=True)
    except ContractError as exc:
        _record_automatic_perimeter_error(db, event, str(exc))


def plan_perimeter_fact(db: Session, perimeter_event) -> None:
    """Freeze an eligible SECURITY_DB/local perimeter fact without affecting cell state.

    Missing canonical identity or an inactive stream deliberately leaves the
    physical movement local-only.  A contradictory company boundary blocks
    only that employee stream for an operator-led reconciliation.
    """
    if automatic_factory(perimeter_event.factory_code):
        if settings.oracle_activity_automatic_company:
            plan_automatic_perimeter_fact(db, perimeter_event)
        return
    badge = perimeter_event.person_id
    if not badge:
        return
    stream = db.scalar(select(OracleActivityState).where(
        OracleActivityState.factory_code == perimeter_event.factory_code,
        OracleActivityState.badge == badge,
        OracleActivityState.active_contract == "DERIVED",
    ))
    if stream is None:
        return
    control = db.get(OracleActivitySettings, 1)
    if not control or not control.enabled or not control.mapping_revision:
        return
    admin_config = db.get(OracleActivityAdminConfig, 1)
    if db.scalar(select(OracleActivityEligibility.id).where(
        OracleActivityEligibility.factory_code == perimeter_event.factory_code,
        OracleActivityEligibility.badge == badge,
        OracleActivityEligibility.eligible.is_(True))) is None:
        return
    from app.services.oracle_activity_planner import Boundary
    at = perimeter_event.effective_event_datetime or perimeter_event.event_datetime
    previous = _state(stream.state_json)
    if (perimeter_event.direction == "EXIT" and stream.workstation_active
            and stream.workstation_blocked_reason is None and previous.inside_cell):
        reason = "Factory OUT found an incomplete workstation activity; reconcile an explicit Workstation OUT"
        stream.workstation_blocked_reason = reason
        db.add(OracleActivityAudit(
            action="WORKSTATION_RECONCILIATION_REQUIRED",
            actor="system:factory-perimeter",
            at=at,
            detail={
                "factory_code": perimeter_event.factory_code,
                "badge": badge,
                "perimeter_event_id": perimeter_event.id,
                "source_system": perimeter_event.source_system,
                "workstation_last_at": previous.last_at.isoformat() if previous.last_at else None,
                "workstation_activity": _state_json(previous)["activity"],
                "reason": reason,
            },
        ))
    company_domain = stream.company_active
    if not company_domain:
        return
    if company_domain and (not admin_config or not admin_config.company_time_reviewed):
        stream.company_blocked_reason = "Company Time mapping has not been separately reviewed"
        company_domain = False
    if perimeter_event.direction == "ENTER" and not company_domain:
        return
    boundary = Boundary.COMPANY_IN if perimeter_event.direction == "ENTER" else Boundary.COMPANY_OUT
    try:
        plan_source_fact(
            db,
            Fact(str(perimeter_event.id), perimeter_event.factory_code, badge, at,
                 boundary, source_type=perimeter_event.source_system or "FACTORY_PERIMETER"),
            Contract((admin_config.mapping_json or {}).get("company_payroll_type") if company_domain else None, ()), mapping_revision=control.mapping_revision,
            source_payload={"physical_perimeter_event_id": perimeter_event.id,
                            "source_system": perimeter_event.source_system,
                            "direction": perimeter_event.direction, "event_at": at.isoformat()},
            cutover_after=stream.cutover_after,
            physical_perimeter_event_id=perimeter_event.id,
        )
    except ContractError as exc:
        stream.company_blocked_reason = str(exc)[:255]


def disable_activity_transmission(db: Session) -> None:
    row = db.scalar(select(OracleActivitySettings).where(OracleActivitySettings.id == 1).with_for_update())
    if row:
        row.transmission_enabled = False
        row.workstation_transmission_enabled = False
        row.perimeter_transmission_enabled = False


def claim_next_activity_message(session_factory) -> int | None:
    if not settings.oracle_activity_enabled:
        return None
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        control = db.get(OracleActivitySettings, 1)
        # Domain flags gate individual claims. A global planner activation
        # must never arm delivery for either domain.
        if not control or not control.enabled or not control.mapping_revision:
            return None
        stmt = select(OracleActivityMessage).where(
            OracleActivityMessage.delivery_status.in_(["PENDING", "RETRY"]),
            (OracleActivityMessage.next_attempt_at.is_(None) | (OracleActivityMessage.next_attempt_at <= now)),
        ).order_by(OracleActivityMessage.sequence).with_for_update(skip_locked=True)
        for message in db.scalars(stmt):
            if message.domain == "COMPANY" and not (
                settings.oracle_activity_factory_perimeter_enabled and control.perimeter_transmission_enabled
            ):
                continue
            if message.domain == "WORKSTATION" and not (
                control.transmission_enabled and control.workstation_transmission_enabled
                and settings.oracle_activity_transmission_enabled
            ):
                continue
            stream_active = db.scalar(select(OracleActivityState.id).where(
                OracleActivityState.factory_code == message.factory_code,
                OracleActivityState.badge == message.badge,
                OracleActivityState.active_contract == "DERIVED",
                (OracleActivityState.company_active.is_(True) if message.domain == "COMPANY" else OracleActivityState.workstation_active.is_(True)),
                (OracleActivityState.company_blocked_reason.is_(None) if message.domain == "COMPANY" else OracleActivityState.workstation_blocked_reason.is_(None)),
            ))
            if not stream_active:
                continue
            predecessor = db.scalar(select(OracleActivityMessage.id).where(
                OracleActivityMessage.factory_code == message.factory_code,
                OracleActivityMessage.badge == message.badge,
                OracleActivityMessage.domain == message.domain,
                OracleActivityMessage.sequence < message.sequence,
                OracleActivityMessage.delivery_status != "SENT",
            ).limit(1))
            if predecessor:
                continue
            message.delivery_status = "SENDING"
            message.next_attempt_at = now
            message.attempt_count += 1
            message_id = message.id
            db.commit()
            return message_id
    return None


def deliver_activity_message(message_id: int, client: OracleClient, session_factory) -> None:
    with session_factory() as db:
        message = db.scalar(select(OracleActivityMessage).where(
            OracleActivityMessage.id == message_id,
        ).with_for_update())
        control = db.get(OracleActivitySettings, 1)
        stream = db.scalar(select(OracleActivityState).where(
            OracleActivityState.factory_code == message.factory_code,
            OracleActivityState.badge == message.badge,
        )) if message is not None else None
        if (not message or message.delivery_status != "SENDING" or not control or not control.enabled
                or not stream or stream.active_contract != "DERIVED"
                or not (stream.company_active if message.domain == "COMPANY" else stream.workstation_active)
                or (stream.company_blocked_reason if message.domain == "COMPANY" else stream.workstation_blocked_reason)):
            if message and message.delivery_status == "SENDING":
                message.delivery_status = "UNKNOWN"
                message.next_attempt_at = None
            db.commit()
            return
        if message.domain == "COMPANY" and not (settings.oracle_activity_factory_perimeter_enabled and control.perimeter_transmission_enabled):
            message.delivery_status = "PENDING"; message.attempt_count -= 1; message.next_attempt_at = None; db.commit(); return
        if message.domain == "WORKSTATION" and not (
            control.transmission_enabled and control.workstation_transmission_enabled
            and settings.oracle_activity_transmission_enabled
        ):
            message.delivery_status = "PENDING"
            message.attempt_count -= 1
            message.next_attempt_at = None
            db.commit()
            return
        started = datetime.now(timezone.utc)
        # OracleClient.send_payload shares credential/TLS/response classification
        # with the established one-event transport. Payload is immutable.
        result = client.send_payload(message.payload)
        finished = datetime.now(timezone.utc)
        db.add(OracleActivityAttempt(
            message_id=message.id, attempt_number=message.attempt_count, started_at=started,
            finished_at=finished, endpoint=client.endpoint, http_status=result.status_code,
            result=result.result, retryable=result.retryable, ambiguous=result.ambiguous,
            duration_ms=result.duration_ms, request_payload=result.request_payload,
            response_payload=result.response_payload, error_message=result.error_message,
            oracle_request_id=result.oracle_request_id, oracle_event_id=result.oracle_event_id,
        ))
        message.delivery_status = result.result
        if result.result == "SENT":
            message.sent_at = finished
            message.next_attempt_at = None
            message.oracle_request_id = result.oracle_request_id
            message.oracle_event_id = result.oracle_event_id
        elif result.retryable:
            message.next_attempt_at = finished + timedelta(seconds=min(5 * (2 ** (message.attempt_count - 1)), 600))
        else:
            message.next_attempt_at = None
        db.commit()


def worker_activity_cycle(client: OracleClient, session_factory) -> bool:
    message_id = claim_next_activity_message(session_factory)
    if message_id is None:
        return False
    try:
        deliver_activity_message(message_id, client, session_factory)
    except Exception:
        # A crash after claim/network start is ambiguous; never blind-retry.
        with session_factory() as db:
            message = db.get(OracleActivityMessage, message_id)
            if message and message.delivery_status == "SENDING":
                claimed_at = message.next_attempt_at or datetime.now(timezone.utc)
                message.delivery_status = "UNKNOWN"
                message.next_attempt_at = None
                now = datetime.now(timezone.utc)
                db.add(OracleActivityAttempt(
                    message_id=message.id, attempt_number=message.attempt_count,
                    started_at=claimed_at, finished_at=now,
                    endpoint=client.endpoint, http_status=None, result="UNKNOWN",
                    retryable=False, ambiguous=True, duration_ms=0,
                    request_payload=message.payload, response_payload=None,
                    error_message="Transport raised after delivery claim; reconcile before retry",
                ))
                db.commit()
        return True
    return True


def activity_monitoring_for_physical_event(db: Session, event_id: str, *, perimeter: bool = False) -> list[dict]:
    """Return derived requests linked to a physical punch, oldest first."""
    from app.models.oracle_activity import OracleActivityAttempt
    column = OracleActivityMessage.physical_perimeter_event_id if perimeter else OracleActivityMessage.physical_event_id
    rows = db.execute(select(OracleActivityMessage).where(
        column == event_id,
    ).order_by(OracleActivityMessage.sequence, OracleActivityMessage.ordinal)).scalars().all()
    return [{
        "id": row.id, "request_number": row.request_number, "sequence": row.sequence,
        "ordinal": row.ordinal, "direction": row.direction, "event_at": row.event_at,
        "delivery_status": row.delivery_status, "attempt_count": row.attempt_count,
        "payload": row.payload, "payload_sha256": row.payload_sha256,
        "mapping_revision": row.mapping_revision, "oracle_request_id": row.oracle_request_id,
        "oracle_event_id": row.oracle_event_id,
        "attempts": [{
            "id": attempt.id, "attempt_number": attempt.attempt_number,
            "started_at": attempt.started_at, "finished_at": attempt.finished_at,
            "endpoint": attempt.endpoint, "http_status": attempt.http_status,
            "result": attempt.result, "retryable": attempt.retryable, "ambiguous": attempt.ambiguous,
            "duration_ms": attempt.duration_ms, "request_payload": attempt.request_payload,
            "response_payload": attempt.response_payload, "error_message": attempt.error_message,
            "oracle_request_id": attempt.oracle_request_id, "oracle_event_id": attempt.oracle_event_id,
        } for attempt in db.scalars(select(OracleActivityAttempt).where(
            OracleActivityAttempt.message_id == row.id,
        ).order_by(OracleActivityAttempt.attempt_number)).all()],
    } for row in rows]


def recover_stale_activity_messages(session_factory, stale_seconds: int = 300) -> int:
    # Keep the independent route completely inert in the normal legacy setup.
    # In particular, worker startup must not open an outbox transaction unless
    # the derived planner is explicitly configured for this installation.
    if not settings.oracle_activity_enabled:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(stale_seconds, 1))
    with session_factory() as db:
        stale = db.scalars(select(OracleActivityMessage).where(
            OracleActivityMessage.delivery_status == "SENDING",
        ).with_for_update(skip_locked=True)).all()
        changed = 0
        for message in stale:
            claimed_at = message.next_attempt_at
            if claimed_at is not None and claimed_at.tzinfo is None:
                claimed_at = claimed_at.replace(tzinfo=timezone.utc)
            # No durable pre-send claim time means the operation may have crossed
            # the network boundary before process death: quarantine as UNKNOWN.
            if claimed_at is None or claimed_at <= cutoff:
                message.delivery_status = "UNKNOWN"
                message.next_attempt_at = None
                existing_attempt = db.scalar(select(OracleActivityAttempt.id).where(
                    OracleActivityAttempt.message_id == message.id,
                    OracleActivityAttempt.attempt_number == message.attempt_count,
                ))
                if not existing_attempt:
                    finished = datetime.now(timezone.utc)
                    db.add(OracleActivityAttempt(
                        message_id=message.id, attempt_number=message.attempt_count,
                        started_at=claimed_at or finished, finished_at=finished,
                        endpoint=OracleClient().endpoint, http_status=None,
                        result="UNKNOWN", retryable=False, ambiguous=True,
                        duration_ms=0, request_payload=message.payload,
                        response_payload=None,
                        error_message="Worker restarted with an in-flight request; reconcile before retry",
                    ))
                changed += 1
        db.commit()
        return changed
