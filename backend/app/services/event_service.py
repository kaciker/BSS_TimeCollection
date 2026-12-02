from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.domain.enums import IdentificationMethod, IdentificationMode, StateEffect, WorkerState
from app.models.action import Action
from app.models.terminal import Terminal
from app.models.time_event import TimeEvent
from app.schemas.terminal import CapturedEvent, ScanResponse, TerminalAction
from app.services.exit_policy import check_exit_policy
from app.services.person_identity import (
    PersonIdentity,
    PersonIdentityError,
    observe_identity,
    resolve_person_identity,
    resolve_person_identity_by_employee_id,
)
from app.services.state_service import derive_worker_state
from app.services.oracle_readiness import oracle_readiness_errors


def _oracle_request_number(terminal_code: str, event_id: str) -> str:
    """Build a globally unique local request ID within Oracle's 80-char limit."""
    return f"BSS-{terminal_code[:39]}-{event_id}"


def _lock_badge(db: Session, reporter_id: str, person_id: str | None = None) -> None:
    # Serialize state evaluation and capture across all PostgreSQL terminals.
    # A transaction advisory lock also covers a badge with no existing events.
    if db.get_bind().dialect.name == "postgresql":
        identity = f"person:{person_id}" if person_id else f"reporter:{reporter_id}"
        key = int.from_bytes(sha256(identity.encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _get_terminal(db: Session, terminal_code: str) -> Terminal:
    terminal = db.scalar(select(Terminal).where(Terminal.code == terminal_code))
    if terminal is None or not terminal.active or terminal.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Terminal not found or inactive")
    return terminal


def _validate_method(terminal: Terminal, method: IdentificationMethod) -> None:
    allowed = terminal.identification_mode
    if allowed != IdentificationMode.BOTH.value and allowed != method.value:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Identification method is not enabled on this terminal")


def _active_actions(terminal: Terminal, effect: StateEffect) -> list[Action]:
    return sorted(
        [action for action in terminal.actions if action.active and action.show_on_terminal and action.state_effect == effect.value],
        key=lambda action: (action.display_order, action.id),
    )


def _terminal_action(action: Action) -> TerminalAction:
    return TerminalAction(code=action.code, label=action.label, has_subactions=action.requires_subaction, visual_key=action.visual_key)


def _resolve_capture_identity(
    db: Session,
    config,
    reporter_id: str,
    method: IdentificationMethod,
    observed_at: datetime,
) -> PersonIdentity | None:
    if config.badge_source != "EXTERNAL":
        return None
    try:
        if method == IdentificationMethod.KEYPAD:
            identity = resolve_person_identity_by_employee_id(reporter_id)
        else:
            identity = resolve_person_identity(reporter_id)
    except PersonIdentityError as exc:
        unavailable = {
            "ODBC_DRIVER_UNAVAILABLE",
            "CREDENTIALS_UNAVAILABLE",
            "AUTH_FAILED",
            "CONNECTION_FAILED",
            "QUERY_FAILED",
        }
        if exc.category in {"PERSON_NOT_FOUND", "AMBIGUOUS_PERSON"}:
            status_code = 404 if exc.category == "PERSON_NOT_FOUND" else 409
        else:
            status_code = 503 if exc.category in unavailable else 409
        raise HTTPException(
            status_code=status_code,
            detail=f"External person identity: {exc.category}",
        ) from None
    return identity


def _create_event(
    db: Session,
    terminal: Terminal,
    action: Action,
    reporter_id: str,
    method: IdentificationMethod,
    *,
    commit: bool = True,
    event_time: datetime | None = None,
    correlation_id: str | None = None,
    snapshot: TimeEvent | None = None,
    identity: PersonIdentity | None = None,
) -> TimeEvent:
    if terminal.terminal_role != "CELL":
        raise HTTPException(409, "Perimeter terminals cannot create cell time events")
    event_id = str(uuid4())
    # Oracle's live timeEventRequests metadata caps requestNumber at 80 chars.
    # Keep the UUID intact for uniqueness and trim only the descriptive clock code.
    request_number = _oracle_request_number(terminal.code, event_id)
    event_time = event_time or datetime.now(ZoneInfo(settings.event_timezone))
    # work_cell is a local exit-policy attribute, not part of the Oracle TCD context.
    protected_attributes = {"PayrollTimeType", "WORK_AREA", "MACHINE", "CELL"}
    oracle_attributes = {key: value for key, value in (terminal.oracle_attributes or {}).items() if key != "work_cell" and key not in protected_attributes}
    oracle_attributes.update({key: value for key, value in (action.oracle_attributes or {}).items() if key != "work_cell" and key not in protected_attributes})
    structure = terminal.project_line
    branch = structure.subworkshop if structure else None
    workshop = branch.workshop if branch else None
    if snapshot is None and structure and (not structure.active or not branch.active or not workshop.active):
        raise HTTPException(status_code=409, detail="Assigned operational structure is inactive")

    source_person_id = identity.source_person_id if identity else None
    person_id = identity.person_id if identity else None
    credential_id = identity.credential_id if identity else None
    oracle_reporter_id = person_id
    oracle_reporter_id_type = "BADGE" if person_id else None
    if identity is None and snapshot is not None and snapshot.person_id:
        source_person_id = snapshot.source_person_id
        person_id = snapshot.person_id
        credential_id = snapshot.credential_id
        oracle_reporter_id = snapshot.person_id
        oracle_reporter_id_type = "BADGE"

    from app.models.oracle_activity import OracleActivityAdminConfig, OracleActivityEligibility, OracleActivitySettings, OracleActivityState
    from app.models.oracle_catalogue import OracleCell, OracleMachine, OraclePayrollTimeType, OracleWorkArea
    from sqlalchemy import select as sql_select
    from app.services.oracle_activity_outbox import automatic_factory, automatic_terminal
    factory = terminal.factory_code or "DEFAULT"
    automatic = automatic_factory(factory)
    scoped = automatic_terminal(db, terminal)
    activity_stream = None
    if person_id and not automatic:
        activity_stream = db.scalar(sql_select(OracleActivityState).where(
            OracleActivityState.factory_code == (terminal.factory_code or "DEFAULT"),
            OracleActivityState.badge == person_id,
        ))
    activity_control = db.get(OracleActivitySettings, 1)
    delivery_contract = "DERIVED" if (
        automatic or (activity_stream is not None and activity_stream.active_contract == "DERIVED"
        and activity_control is not None and activity_control.enabled
        and activity_stream.workstation_active)
    ) else "LEGACY"
    event = TimeEvent(
        workshop_code=workshop.code if workshop else None,
        workshop_description=workshop.description if workshop else None,
        subworkshop_code=branch.code if branch else None,
        subworkshop_description=branch.description if branch else None,
        project_line_code=structure.code if structure else None,
        project_line_description=structure.description if structure else None,
        oracle_work_area_code=workshop.oracle_work_area_code if workshop else None,
        oracle_machine_code=branch.oracle_machine_code if branch else None,
        oracle_cell_code=structure.oracle_cell_code if structure else None,
        id=event_id,
        correlation_id=correlation_id,
        request_number=request_number,
        terminal_id=terminal.id,
        action_id=action.id,
        terminal_code=terminal.code,
        device_id=terminal.external_device_id,
        action_code=action.code,
        action_label=action.label,
        # Keep the original BSS supplier code in the local/audit snapshot.
        # Oracle's directional supplier event is a separate contract field.
        supplier_device_event=action.supplier_device_event,
        oracle_supplier_event=action.oracle_supplier_event,
        state_effect=action.state_effect,
        reporter_id=reporter_id,
        # Preserve local capture identity semantics. Oracle serialization uses
        # the fixed Badge ID contract.
        reporter_id_type=settings.oracle_reporter_id_type,
        identification_method=method.value,
        source_person_id=source_person_id,
        person_id=person_id,
        credential_id=credential_id,
        oracle_reporter_id=oracle_reporter_id,
        oracle_reporter_id_type=oracle_reporter_id_type,
        event_datetime=event_time,
        event_timezone=settings.event_timezone,
        oracle_attributes=oracle_attributes,
        oracle_payroll_time_type=action.oracle_payroll_time_type,
        oracle_mapping_error=None,
        # Keep capture available locally; events without a frozen Person ID
        # are held out of Oracle delivery for reconciliation.
        delivery_contract=delivery_contract,
        delivery_status="PENDING",
    )
    if snapshot is not None:
        for field in (
            "terminal_code",
            "device_id",
            "workshop_code",
            "workshop_description",
            "subworkshop_code",
            "subworkshop_description",
            "project_line_code",
            "project_line_description",
        ):
            setattr(event, field, getattr(snapshot, field))
        event.oracle_attributes = {
            **(snapshot.oracle_attributes or {}),
            **{k: v for k, v in (action.oracle_attributes or {}).items() if k != "work_cell" and k not in protected_attributes},
        }
        # A coupled automatic cell exit is a new event and uses the explicit
        # selected EXIT action mapping; only the employee and local structure
        # context are inherited from the source event.
        event.oracle_payroll_time_type = action.oracle_payroll_time_type
        event.oracle_work_area_code = snapshot.oracle_work_area_code
        event.oracle_machine_code = snapshot.oracle_machine_code
        event.oracle_cell_code = snapshot.oracle_cell_code
    errors = oracle_readiness_errors(event, db)
    event.oracle_mapping_error = "; ".join(errors)[:255] if errors else None
    db.add(event)
    if automatic and not scoped:
        event.delivery_status = "LOCAL_ONLY"
        event.oracle_mapping_error = "Terminal has no active, valid Oracle structure mapping"
    elif delivery_contract == "DERIVED":
        # The physical event and derived requests share this DB transaction.
        # Planning errors never roll back or alter the local T&A punch.
        db.flush()
        try:
            from app.services.oracle_activity_planner import Activity, Boundary, Contract, ContractError, Fact
            from app.services.oracle_activity_outbox import automatic_stream, plan_source_fact
            payroll = event.oracle_payroll_time_type
            activity = None
            admin_config = db.get(OracleActivityAdminConfig, 1)
            action_mapping = (
                {"mode": "ENTER" if action.state_effect == StateEffect.ENTER.value else action.oracle_activity_mode,
                 "payroll_time_type": action.oracle_payroll_time_type}
                if automatic else
                (admin_config.mapping_json or {}).get("workstation_actions", {}).get(action.code) if admin_config else None
            )
            if not action_mapping or not action_mapping.get("mode"):
                raise ContractError("Action has no configured Oracle activity mapping" if automatic
                                    else "Action is not included in the reviewed Model B mapping")
            if not automatic and db.scalar(sql_select(OracleActivityEligibility.id).where(
                OracleActivityEligibility.factory_code == (terminal.factory_code or "DEFAULT"),
                OracleActivityEligibility.badge == person_id,
                OracleActivityEligibility.eligible.is_(True))) is None:
                raise ContractError("Employee is not on the reviewed eligibility list")
            mode = action_mapping.get("mode")
            payroll = action_mapping.get("payroll_time_type") or payroll
            if action_mapping.get("payroll_time_type"):
                payroll_record = db.get(OraclePayrollTimeType, action_mapping["payroll_time_type"])
                if not payroll_record or not payroll_record.active:
                    raise ContractError("Reviewed action PayrollTimeType is no longer active")
            if mode in {"ENTER", "TRANSITION"}:
                mapped_values = (event.oracle_work_area_code, event.oracle_machine_code, event.oracle_cell_code)
                if not all(mapped_values):
                    raise ContractError("Activity structure mapping is incomplete")
                work_area = db.get(OracleWorkArea, event.oracle_work_area_code)
                machine = db.get(OracleMachine, event.oracle_machine_code)
                cell = db.get(OracleCell, event.oracle_cell_code)
                if (not work_area or not work_area.active or not machine or not machine.active
                        or not cell or not cell.active or machine.work_area_code != work_area.code
                        or cell.machine_code != machine.code):
                    raise ContractError("Activity Oracle structure mapping is inactive or inconsistent")
            if action.state_effect == StateEffect.ENTER.value:
                if automatic and mode != "ENTER":
                    raise ContractError("ENTER action requires an ENTER Oracle mapping")
                if not all((payroll, event.oracle_work_area_code, event.oracle_machine_code, event.oracle_cell_code)):
                    raise ContractError("ENTER activity mapping is incomplete")
                activity = Activity(payroll, event.oracle_work_area_code, event.oracle_machine_code, event.oracle_cell_code)
                boundary = Boundary.CELL_IN
            else:
                if mode not in {"TRANSITION", "END"}:
                    raise ContractError("EXIT action requires an explicit Oracle activity classification")
                boundary = Boundary.CELL_TRANSITION if mode == "TRANSITION" else Boundary.CELL_OUT
                if mode == "TRANSITION":
                    if not all((payroll, event.oracle_work_area_code, event.oracle_machine_code, event.oracle_cell_code)):
                        raise ContractError("Transition activity mapping is incomplete")
                    activity = Activity(payroll, event.oracle_work_area_code, event.oracle_machine_code, event.oracle_cell_code)
            if automatic:
                if not person_id:
                    raise ContractError("Missing canonical SECURITY_DB identity")
                activity_stream, activity_control, cutoff = automatic_stream(
                    db, factory, person_id, event.event_datetime, "WORKSTATION")
                revision = activity_control.mapping_revision
            else:
                cutoff = activity_stream.cutover_after
                revision = admin_config.mapping_revision
            source, _created = plan_source_fact(
                db,
                Fact(event.id, terminal.factory_code or "DEFAULT", person_id, event.event_datetime, boundary, activity),
                Contract(None, ()), mapping_revision=revision,
                source_payload={"physical_event_id": event.id, "action_code": action.code,
                                "action_classification": mode,
                                "reviewed_payroll_time_type": payroll,
                                "event_at": event.event_datetime.isoformat()},
                cutover_after=cutoff, physical_event_id=event.id, automatic=automatic,
            )
            if automatic:
                event.oracle_mapping_error = source.block_reason
                if source.planning_status == "NOOP":
                    event.delivery_status = "LOCAL_ONLY"
        except ContractError as exc:
            if automatic:
                event.delivery_status = "LOCAL_ONLY"
                event.oracle_mapping_error = str(exc)[:255]
            else:
                if activity_stream is not None:
                    activity_stream.workstation_blocked_reason = str(exc)[:255]
                event.oracle_mapping_error = (event.oracle_mapping_error or "")
    if commit:
        db.commit()
        db.refresh(event)
    return event


def _event_response(event: TimeEvent) -> CapturedEvent:
    return CapturedEvent(
        id=event.id,
        action_code=event.action_code,
        action_label=event.action_label,
        event_datetime=event.event_datetime,
        delivery_status=event.delivery_status,
    )


def scan(
    db: Session,
    terminal_code: str,
    reporter_id: str,
    method: IdentificationMethod,
    *,
    commit: bool = True,
) -> ScanResponse:
    from app.services.perimeter_service import (
        settings_for,
        is_person_inside,
        is_inside,
        is_duplicate,
        remember_read,
        perimeter_scan,
        check_badge_source,
    )

    terminal = _get_terminal(db, terminal_code)
    _validate_method(terminal, method)

    if terminal.terminal_role != "CELL":
        return ScanResponse(**perimeter_scan(db, terminal, reporter_id, method))
    config = settings_for(db, terminal.factory_code)
    now = datetime.now(timezone.utc)
    identity = _resolve_capture_identity(db, config, reporter_id, method, now)
    _lock_badge(db, reporter_id, identity.person_id if identity else None)
    if identity is not None and method == IdentificationMethod.RFID:
        observe_identity(db, config.factory_code, identity, observed_at=now)
    current_state = derive_worker_state(
        db,
        reporter_id,
        terminal.factory_code,
        person_id=identity.person_id if identity else None,
    )
    if config.enabled:
        if config.badge_source == "EXTERNAL":
            check_badge_source(config, reporter_id, identity=identity)
            if current_state == WorkerState.OUTSIDE and not is_person_inside(db, terminal.factory_code, identity):
                raise HTTPException(409, "Employee has not entered the factory perimeter")
        elif current_state == WorkerState.OUTSIDE and not is_inside(db, terminal.factory_code, reporter_id):
            raise HTTPException(409, "Badge has not entered the factory perimeter")
    if is_duplicate(db, config, terminal, reporter_id, now, person_id=identity.person_id if identity else None):
        if current_state == WorkerState.OUTSIDE:
            return ScanResponse(flow="DUPLICATE_IGNORED", worker_state=current_state.value)
        if identity is not None:
            from app.models.time_event import TimeEvent
            previous = db.scalar(
                select(TimeEvent)
                .where(TimeEvent.person_id == identity.person_id)
                .where(TimeEvent.state_effect == StateEffect.ENTER.value)
                .order_by(TimeEvent.event_datetime.desc(), TimeEvent.created_at.desc(), TimeEvent.id.desc())
                .limit(1)
            )
            if previous is not None and previous.reporter_id == reporter_id:
                return ScanResponse(flow="DUPLICATE_IGNORED", worker_state=current_state.value)
        else:
            return ScanResponse(flow="DUPLICATE_IGNORED", worker_state=current_state.value)

    if current_state == WorkerState.OUTSIDE:
        entry_actions = _active_actions(terminal, StateEffect.ENTER)
        if len(entry_actions) != 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Terminal must have exactly one active ENTER action for automatic entry",
            )
        remember_read(db, terminal, reporter_id, now, person_id=identity.person_id if identity else None)
        event = _create_event(
            db,
            terminal,
            entry_actions[0],
            reporter_id,
            method,
            commit=commit,
            identity=identity,
        )
        return ScanResponse(flow="ENTRY_RECORDED", worker_state=WorkerState.INSIDE.value, event=_event_response(event))

    check_exit_policy(
        db,
        terminal,
        reporter_id,
        person_id=identity.person_id if identity else None,
    )
    enabled_exits = _active_actions(terminal, StateEffect.EXIT)
    enabled_ids = {action.id for action in enabled_exits}
    exit_actions = [action for action in enabled_exits if action.parent_action_id is None or action.parent_action_id not in enabled_ids]
    if not exit_actions:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Terminal has no active EXIT actions")
    return ScanResponse(
        flow="EXIT_REQUIRED",
        worker_state=WorkerState.INSIDE.value,
        actions=[_terminal_action(action) for action in exit_actions],
    )


def record_exit(
    db: Session,
    terminal_code: str,
    reporter_id: str,
    method: IdentificationMethod,
    action_code: str,
    *,
    commit: bool = True,
) -> ScanResponse:
    terminal = _get_terminal(db, terminal_code)
    _validate_method(terminal, method)
    if terminal.terminal_role != "CELL":
        raise HTTPException(409, "Perimeter terminals do not accept cell exit actions")
    from app.services.perimeter_service import settings_for, is_duplicate, remember_read

    config = settings_for(db, terminal.factory_code)
    now = datetime.now(timezone.utc)
    identity = _resolve_capture_identity(db, config, reporter_id, method, now)
    _lock_badge(db, reporter_id, identity.person_id if identity else None)
    current_state = derive_worker_state(
        db,
        reporter_id,
        terminal.factory_code,
        person_id=identity.person_id if identity else None,
    )
    if current_state != WorkerState.INSIDE and is_duplicate(db, config, terminal, reporter_id, now, person_id=identity.person_id if identity else None):
        return ScanResponse(flow="DUPLICATE_IGNORED", worker_state=current_state.value)
    if current_state != WorkerState.INSIDE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Worker is not currently inside according to local TCD events")

    check_exit_policy(
        db,
        terminal,
        reporter_id,
        person_id=identity.person_id if identity else None,
    )
    exit_actions = _active_actions(terminal, StateEffect.EXIT)
    action = next((item for item in exit_actions if item.code == action_code), None)
    if action is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Exit action is not enabled on this terminal")

    if action.requires_subaction:
        children = sorted(
            [item for item in exit_actions if item.parent_action_id == action.id],
            key=lambda item: (item.display_order, item.id),
        )
        if not children:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Selected exit action has no active sub-actions")
        return ScanResponse(
            flow="SUBACTION_REQUIRED",
            worker_state=WorkerState.INSIDE.value,
            actions=[_terminal_action(item) for item in children],
        )

    if action.parent_action_id is not None:
        parent = next((item for item in exit_actions if item.id == action.parent_action_id), None)
        if parent is not None and not parent.requires_subaction:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Sub-action parent is not enabled on this terminal")

    remember_read(db, terminal, reporter_id, now, person_id=identity.person_id if identity else None)
    event = _create_event(
        db,
        terminal,
        action,
        reporter_id,
        method,
        commit=commit,
        identity=identity,
    )
    return ScanResponse(flow="EXIT_RECORDED", worker_state=WorkerState.OUTSIDE.value, event=_event_response(event))
