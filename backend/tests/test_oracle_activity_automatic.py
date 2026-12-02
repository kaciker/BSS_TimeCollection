"""Production-path regressions for a new worker without enrollment."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from app.core.config import settings
from app.domain.enums import IdentificationMethod
from app.integrations.oracle.client import DeliveryResult
from app.models.action import Action
from app.models.oracle_activity import (OracleActivityAttempt, OracleActivityEligibility,
    OracleActivityMessage, OracleActivitySource, OracleActivityState, OracleActivitySettings)
from app.models.oracle_catalogue import OracleWorkArea, OracleMachine, OracleCell, OraclePayrollTimeType
from app.models.perimeter import FactoryPerimeterEvent
from app.models.structure import Workshop, Subworkshop, ProjectLine
from app.models.terminal import Terminal
from app.services.event_service import _create_event
from app.services.oracle_activity_outbox import plan_perimeter_fact, worker_activity_cycle
from app.services.person_identity import PersonIdentity
from test_monitoring import monitor, add_event

AT = datetime(2026, 12, 3, 5, tzinfo=timezone.utc)

@pytest.fixture
def automatic(monitor, monkeypatch):
    client, db = monitor
    for key, value in {
        "oracle_activity_automatic_factory": "ARGANDA",
        "oracle_activity_automatic_terminals": "POC",
        "oracle_activity_automatic_company": True,
        "oracle_activity_automatic_cutover": AT.isoformat(),
        "oracle_activity_enabled": True,
        "oracle_activity_transmission_enabled": True,
        "oracle_activity_factory_perimeter_enabled": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    db.add_all([OracleWorkArea(code="WA", description="Area"),
        OracleMachine(code="M", description="Machine", work_area_code="WA"),
        OracleCell(code="C", description="Cell", machine_code="M")])
    for code in ("Workshop Entry ES", "Break ES", "Company Time ES"):
        existing = db.get(OraclePayrollTimeType, code)
        if existing is None:
            db.add(OraclePayrollTimeType(code=code))
        else:
            existing.active = True
    db.flush()
    workshop = Workshop(code="W", description="Workshop", oracle_work_area_code="WA")
    branch = Subworkshop(code="S", description="Sub", workshop=workshop, oracle_machine_code="M")
    line = ProjectLine(code="L", description="Line", subworkshop=branch, oracle_cell_code="C")
    terminal = Terminal(code="POC", name="Pilot", factory_code="ARGANDA", external_device_id="POC", project_line=line)
    other = Terminal(code="OTHER-CLOCK", name="Not mapped", factory_code="ARGANDA", external_device_id="OTHER-CLOCK")
    perimeter = Terminal(code="GATE", name="Gate", factory_code="ARGANDA",
                         external_device_id="GATE", terminal_role="PERIMETER_BOTH")
    actions = [Action(code=code, label=code, supplier_device_event=code,
        state_effect=effect, oracle_activity_mode=mode, oracle_payroll_time_type=payroll)
        for code, effect, mode, payroll in (
        ("START_WORK", "ENTER", None, "Workshop Entry ES"),
        ("BOCADILLO", "EXIT", "TRANSITION", "Break ES"),
        ("END_WORK", "EXIT", "END", None),
        ("UNMAPPED", "EXIT", None, None))]
    db.add_all([terminal, other, perimeter, *actions])
    db.commit()
    # Same setting as production SessionLocal, not the default test Session.
    db.autoflush = False
    return client, db, terminal, other, perimeter, actions

def punch(db, terminal, action, minute, badge="NEW-500"):
    identity = PersonIdentity("person-pk-" + badge, badge, "card-pk-" + badge,
                              "credential-" + badge, "reader-" + badge)
    return _create_event(db, terminal, action, identity.reader_id, IdentificationMethod.RFID,
                         identity=identity, event_time=AT + timedelta(minutes=minute))

def movement(db, terminal, minute, direction, badge="NEW-500"):
    at = AT + timedelta(minutes=minute)
    event = FactoryPerimeterEvent(id=f"gate-{badge}-{minute}", factory_code="ARGANDA",
        terminal_id=terminal.id, reporter_id="reader-" + badge, person_id=badge,
        direction=direction, event_datetime=at, effective_event_datetime=at,
        source_system="SQLSERVER_SECURITY_DB", source_transaction_id=f"tx-{badge}-{minute}",
        correlation_id=f"corr-{badge}-{minute}")
    db.add(event)
    db.flush()
    plan_perimeter_fact(db, event)
    db.commit()
    return event

def messages(db, domain):
    return db.scalars(select(OracleActivityMessage).where(OracleActivityMessage.domain == domain)
                      .order_by(OracleActivityMessage.sequence)).all()

def payroll(message):
    return message.payload["timeEvents"][0]["timeEventAttributes"][0]["value"]

def test_new_worker_full_day_without_any_enrollment_or_history(automatic):
    _, db, terminal, _, gate, (start, pause, stop, _) = automatic
    assert not db.scalars(select(OracleActivityState)).all()
    movement(db, gate, 1, "ENTER")
    punch(db, terminal, start, 2)
    punch(db, terminal, pause, 3)
    punch(db, terminal, start, 4)
    punch(db, terminal, stop, 5)
    movement(db, gate, 6, "EXIT")
    assert not db.scalars(select(OracleActivityEligibility)).all()
    work = messages(db, "WORKSTATION")
    assert [(m.direction, payroll(m)) for m in work] == [
        ("IN", "Workshop Entry ES"), ("OUT", "Workshop Entry ES"),
        ("IN", "Break ES"), ("OUT", "Break ES"), ("IN", "Workshop Entry ES"),
        ("OUT", "Workshop Entry ES")]
    assert [m.sequence for m in work] == list(range(1, 7))
    assert work[1].event_at == work[2].event_at
    assert work[3].event_at == work[4].event_at
    company = messages(db, "COMPANY")
    assert [m.direction for m in company] == ["IN", "OUT"]
    for row in company + work:
        payload = row.payload["timeEvents"][0]
        assert payload["reporterId"] == "NEW-500" and payload["reporterIdType"] == "BADGE"
        assert len(row.payload["timeEvents"]) == 1
        assert payload["supplierDeviceEvent"].endswith("_IN_2" if row.direction == "IN" else "_OUT_2")
    assert all(len(m.payload["timeEvents"][0]["timeEventAttributes"]) == 1 for m in company)
    assert all(len(m.payload["timeEvents"][0]["timeEventAttributes"]) == 4 for m in work)

def test_legacy_pending_does_not_block_and_outside_scope_stays_local(automatic):
    _, db, terminal, other, gate, (start, _, stop, _) = automatic
    old = add_event(db, "NEW-500", "OLD-CLOCK", "ENTER", 1)
    event = punch(db, terminal, start, 1)
    assert event.delivery_contract == "DERIVED"
    excluded = punch(db, other, start, 2, "OTHER-EMPLOYEE")
    assert excluded.delivery_status == "LOCAL_ONLY"
    assert db.get(type(old), old.id).delivery_status == "PENDING"
    assert len(messages(db, "WORKSTATION")) == 1

def test_first_out_does_not_fabricate_in_or_block_next_real_entry(automatic):
    _, db, terminal, _, gate, (start, pause, stop, _) = automatic
    movement(db, gate, 1, "EXIT")
    first = punch(db, terminal, stop, 2)
    assert first.delivery_status == "LOCAL_ONLY"
    assert not messages(db, "COMPANY") and not messages(db, "WORKSTATION")
    movement(db, gate, 3, "ENTER")
    punch(db, terminal, start, 4)
    movement(db, gate, 5, "EXIT")
    assert [m.direction for m in messages(db, "WORKSTATION")] == ["IN"]
    assert [m.direction for m in messages(db, "COMPANY")] == ["IN", "OUT"]
    punch(db, terminal, stop, 6)
    assert [m.direction for m in messages(db, "WORKSTATION")] == ["IN", "OUT"]

def test_first_transition_opens_only_genuine_new_activity(automatic):
    _, db, terminal, _, _, (start, pause, stop, _) = automatic
    punch(db, terminal, pause, 1)
    punch(db, terminal, start, 2)
    assert [(m.direction, payroll(m)) for m in messages(db, "WORKSTATION")] == [
        ("IN", "Break ES"), ("OUT", "Break ES"), ("IN", "Workshop Entry ES")]

def test_no_replay_or_missing_mapping_holds_new_worker(automatic):
    _, db, terminal, _, gate, (start, _, _, unmapped) = automatic
    movement(db, gate, -1, "ENTER")
    before = punch(db, terminal, start, -1)
    bad = punch(db, terminal, unmapped, 1)
    assert before.delivery_status == bad.delivery_status == "LOCAL_ONLY"
    punch(db, terminal, start, 2)
    assert len(messages(db, "WORKSTATION")) == 1
    assert not messages(db, "COMPANY")

def test_actual_attempts_visible_in_common_log_and_perimeter_detail(automatic):
    client, db, terminal, _, gate, (start, _, _, _) = automatic
    company = movement(db, gate, 1, "ENTER")
    cell = punch(db, terminal, start, 2)
    for row in messages(db, "COMPANY") + messages(db, "WORKSTATION"):
        row.delivery_status = "SENT"
        row.attempt_count = 1
        db.add(OracleActivityAttempt(message_id=row.id, attempt_number=1,
            started_at=AT + timedelta(minutes=3), finished_at=AT + timedelta(minutes=3),
            endpoint="https://oracle.invalid", http_status=201, result="SENT", duration_ms=1,
            request_payload=row.payload, response_payload={"accepted": True}))
    db.commit()
    response = client.get("/api/v1/admin/monitoring/attempts?reporter_id=NEW-500&result=SENT")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 2
    assert {item["event_id"] for item in data["items"]} == {cell.id, "perimeter:" + company.id}
    assert client.get("/api/v1/admin/monitoring/attempts?terminal_code=GATE").json()["total"] == 1
    detail = client.get("/api/v1/admin/monitoring/events/perimeter:" + company.id).json()
    assert detail["derived_messages"][0]["attempts"][0]["http_status"] == 201
    assert detail["event"]["delivery_status"] == "SENT"
    assert client.get("/api/v1/admin/monitoring/events?reporter_id=NEW-500&delivery_status=SENT").json()["total"] == 2


def test_new_security_db_worker_is_captured_by_real_scan_path(automatic, monkeypatch):
    from app.models.perimeter import FactoryPerimeterSettings
    from app.services import event_service
    from app.models.person_badge_assignment import PersonBadgeAssignment
    from datetime import datetime
    _, db, terminal, _, _, (start, pause, stop, _) = automatic
    terminal.actions = [start, pause, stop]
    db.add(FactoryPerimeterSettings(factory_code="ARGANDA", enabled=False,
                                    badge_source="EXTERNAL", dedup_enabled=False))
    db.commit()
    monkeypatch.setattr(settings, "oracle_activity_automatic_cutover",
                        (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
    identity = PersonIdentity("security-pk", "000501", "card-pk", "card-number", "123456789")
    monkeypatch.setattr(event_service, "resolve_person_identity", lambda reader: identity)
    assert not db.scalars(select(PersonBadgeAssignment)).all()
    result = event_service.scan(db, terminal.code, identity.reader_id, IdentificationMethod.RFID)
    assert result.flow == "ENTRY_RECORDED"
    row = messages(db, "WORKSTATION")[0]
    assert row.payload["timeEvents"][0]["reporterId"] == "000501"
    assert not db.scalars(select(OracleActivityEligibility)).all()


def test_worker_actually_sends_frozen_request_for_new_employee(automatic):
    from sqlalchemy.orm import Session
    _, db, terminal, _, _, (start, pause, stop, _) = automatic
    punch(db, terminal, start, 1)
    punch(db, terminal, pause, 2)
    engine = db.get_bind()
    db.commit()
    sent = []
    class MockOracle:
        endpoint = "https://oracle.invalid/events"
        def send_payload(self, payload):
            sent.append(payload)
            return DeliveryResult(result="SENT", retryable=False, ambiguous=False,
                status_code=201, duration_ms=1, request_payload=payload,
                response_payload={"accepted": True}, error_message=None,
                oracle_request_id="REQ", oracle_event_id="EVENT")
    for _ in range(3):
        assert worker_activity_cycle(MockOracle(), lambda: Session(engine, autoflush=False))
    assert not worker_activity_cycle(MockOracle(), lambda: Session(engine, autoflush=False))
    db.expire_all()
    assert [m.payload for m in messages(db, "WORKSTATION")] == sent
    assert all(m.delivery_status == "SENT" and m.oracle_request_id == "REQ"
               for m in messages(db, "WORKSTATION"))
    assert [a.http_status for a in db.scalars(select(OracleActivityAttempt)).all()] == [201, 201, 201]


def test_new_terminal_mapping_takes_effect_without_environment_or_employee_changes(automatic):
    _, db, terminal, other, _, (start, pause, stop, _) = automatic
    # Deliberately retain the old environment list. It must not be a gate.
    assert settings.oracle_activity_automatic_terminals == "POC"
    first = punch(db, other, start, 1, "NEW-TERMINAL-BADGE")
    assert first.delivery_status == "LOCAL_ONLY"
    assert not messages(db, "WORKSTATION")
    other.project_line = terminal.project_line
    db.commit()
    second = punch(db, other, start, 2, "NEW-TERMINAL-BADGE")
    assert second.delivery_contract == "DERIVED"
    rows = messages(db, "WORKSTATION")
    assert len(rows) == 1 and rows[0].physical_event_id == second.id
    assert rows[0].payload["timeEvents"][0]["reporterId"] == "NEW-TERMINAL-BADGE"
    assert not db.scalars(select(OracleActivityEligibility)).all()


def test_unmapped_terminal_end_cannot_close_a_mapped_terminal_activity(automatic):
    _, db, terminal, other, _, (start, pause, stop, _) = automatic
    punch(db, terminal, start, 1)
    assert punch(db, other, stop, 2).delivery_status == "LOCAL_ONLY"
    assert [row.direction for row in messages(db, "WORKSTATION")] == ["IN"]
