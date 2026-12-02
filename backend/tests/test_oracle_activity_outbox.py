"""Isolated persistence and mocked transport tests for the derived outbox."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import worker
from app.db.base import Base
from app.integrations.oracle.client import DeliveryResult
from app.models.oracle_activity import (
    OracleActivityAdminConfig, OracleActivityAttempt, OracleActivityAudit, OracleActivityEligibility, OracleActivityMessage, OracleActivitySettings, OracleActivityState,
    OracleActivitySource,
)
from app.services.oracle_activity_outbox import (
    activate_stream, claim_next_activity_message, deliver_activity_message,
    disable_activity_transmission, plan_source_fact, recover_stale_activity_messages,
    worker_activity_cycle,
)
from app.services.oracle_activity_planner import Activity, Boundary, Contract, ContractError, Fact
from types import SimpleNamespace
from app.core.config import settings


@pytest.fixture
def outbox_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(OracleActivityAdminConfig(id=1, mapping_revision="test-r1", mapping_json={"company_payroll_type":"Company Time ES","workstation_actions":{}}, company_time_reviewed=True, review_reference="test", updated_at=AT, updated_by="test"))
        db.add(OracleActivityEligibility(factory_code="F1", badge="B1", eligible=True, review_reference="test", updated_at=AT, updated_by="test"))
        db.commit()
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(settings, "oracle_activity_transmission_enabled", False)
    yield engine, factory
    engine.dispose()


AT = datetime(2026, 11, 27, 7, tzinfo=timezone.utc)
WORK = Activity("Workshop Entry ES", "439", "4391", "54T")
BREAK = Activity("Break ES", "439", "4391", "54T")
CONTRACT = Contract(None, ())


def activate(db, factory="F1", badge="B1"):
    stream = activate_stream(db, factory, badge, effective_after=AT,
                             mapping_revision="test-r1", reconciled=True,
                             workstation=True, company=True)
    db.commit()
    return stream


def add(db, at, source, boundary, activity=None, badge="B1"):
    return plan_source_fact(
        db, Fact(source, "F1", badge, at, boundary, activity), CONTRACT,
        mapping_revision="test-r1", source_payload={"source": source}, cutover_after=AT,
        physical_event_id=f"physical-{source}",
    )


def test_company_state_survives_transaction_and_restart(outbox_db, monkeypatch):
    _, factory = outbox_db
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
    company = Contract("Company Time ES", ())
    with factory() as db:
        activate(db)
        db.commit()
    with factory() as db:
        plan_source_fact(db, Fact("in", "F1", "B1", AT + timedelta(minutes=1), Boundary.COMPANY_IN, source_type="SECURITY_DB"), company, mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        db.commit()
    # A new Session simulates a worker/API restart and must deserialize the
    # persisted timezone-aware company clock before accepting its matching OUT.
    with factory() as db:
        plan_source_fact(db, Fact("out", "F1", "B1", AT + timedelta(minutes=2), Boundary.COMPANY_OUT, source_type="SECURITY_DB"), company, mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        db.commit()
        rows = db.scalars(select(OracleActivityMessage).where(OracleActivityMessage.domain == "COMPANY").order_by(OracleActivityMessage.sequence)).all()
        assert [row.direction for row in rows] == ["IN", "OUT"]


def test_company_send_rechecks_gate_after_claim(outbox_db, monkeypatch):
    _, factory = outbox_db
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
    company = Contract("Company Time ES", ())
    with factory() as db:
        activate(db)
        control = db.get(OracleActivitySettings, 1)
        control.transmission_enabled = True
        control.workstation_transmission_enabled = True
        control.perimeter_transmission_enabled = True
        plan_source_fact(db, Fact("in", "F1", "B1", AT + timedelta(minutes=1), Boundary.COMPANY_IN, source_type="SECURITY_DB"), company, mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        db.commit()
    message_id = claim_next_activity_message(factory)
    assert message_id is not None
    with factory() as db:
        db.get(OracleActivitySettings, 1).perimeter_transmission_enabled = False
        db.commit()
    class Client:
        endpoint = "https://example.invalid"
        def send_payload(self, payload): raise AssertionError("must not send")
    deliver_activity_message(message_id, Client(), factory)
    with factory() as db:
        message = db.get(OracleActivityMessage, message_id)
        assert message.delivery_status == "PENDING" and message.attempt_count == 0


def test_company_out_preserves_workstation_activity_across_sender_domains(outbox_db, monkeypatch):
    _, factory = outbox_db
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
    monkeypatch.setattr(settings, "oracle_activity_transmission_enabled", False)
    company = Contract("Company Time ES", ())
    with factory() as db:
        activate(db)
        plan_source_fact(db, Fact("company-in", "F1", "B1", AT + timedelta(minutes=1),
            Boundary.COMPANY_IN, source_type="SECURITY_DB"), company,
            mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        add(db, AT + timedelta(minutes=2), "cell-in", Boundary.CELL_IN, WORK)
        plan_source_fact(db, Fact("company-out", "F1", "B1", AT + timedelta(minutes=3),
            Boundary.COMPANY_OUT, source_type="SECURITY_DB"), company,
            mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        control = db.get(OracleActivitySettings, 1)
        control.perimeter_transmission_enabled = True
        control.workstation_transmission_enabled = False
        control.transmission_enabled = False
        company_messages = db.scalars(select(OracleActivityMessage).where(
            OracleActivityMessage.domain == "COMPANY").order_by(OracleActivityMessage.sequence)).all()
        workstation_messages = db.scalars(select(OracleActivityMessage).where(
            OracleActivityMessage.domain == "WORKSTATION").order_by(OracleActivityMessage.sequence)).all()
        assert [row.direction for row in company_messages] == ["IN", "OUT"]
        assert [row.direction for row in workstation_messages] == ["IN"]
        assert db.scalar(select(OracleActivityState)).state_json["inside_cell"] is True
        # Simulate delivery of Company IN so the Company OUT becomes claimable.
        company_messages[0].delivery_status = "SENT"
        db.commit()

    claimed = claim_next_activity_message(factory)
    assert claimed == company_messages[1].id
    with factory() as db:
        assert db.get(OracleActivityMessage, claimed).domain == "COMPANY"
        db.get(OracleActivityMessage, claimed).delivery_status = "SENT"
        db.commit()
    # Company delivery completes independently; no cross-domain Workstation
    # OUT is created or needed to advance its sender domain.
    assert claim_next_activity_message(factory) is None
    with factory() as db:
        assert db.get(OracleActivityMessage, workstation_messages[0].id).delivery_status == "PENDING"


def test_factory_exit_without_company_domain_requires_workstation_reconciliation(outbox_db, monkeypatch):
    _, factory = outbox_db
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
    with factory() as db:
        activate(db)
        db.scalar(select(OracleActivityState)).company_active = False
        add(db, AT + timedelta(minutes=1), "cell-in", Boundary.CELL_IN, WORK)
        stream = db.scalar(select(OracleActivityState))
        assert stream.state_json["inside_cell"] is True
        plan = SimpleNamespace(
            person_id="B1", factory_code="F1", direction="EXIT",
            effective_event_datetime=AT + timedelta(minutes=2), event_datetime=AT + timedelta(minutes=2),
            auto_cell_exit_event_id=None, source_system="SECURITY_DB", id=50,
        )
        from app.services.oracle_activity_outbox import plan_perimeter_fact
        plan_perimeter_fact(db, plan)
        assert stream.workstation_blocked_reason is not None
        rows = db.scalars(select(OracleActivityMessage).order_by(OracleActivityMessage.sequence)).all()
        assert [row.domain for row in rows] == ["WORKSTATION"]
        assert [row.direction for row in rows] == ["IN"]
        assert stream.state_json["inside_cell"] is True
        assert stream.state_json["activity"] == {"payroll_type": WORK.payroll_type, "work_area": WORK.work_area, "machine": WORK.machine, "cell": WORK.cell}
        audit = db.scalar(select(OracleActivityAudit).where(OracleActivityAudit.action == "WORKSTATION_RECONCILIATION_REQUIRED"))
        assert audit is not None and audit.detail["perimeter_event_id"] == 50


def test_reconciliation_holds_are_domain_independent(outbox_db, monkeypatch):
    _, factory = outbox_db
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
    with factory() as db:
        activate(db)
        stream = db.scalar(select(OracleActivityState))
        stream.workstation_blocked_reason = "open workstation requires operator review"
        db.commit()
    with factory() as db:
        plan_source_fact(db, Fact("company-in", "F1", "B1", AT + timedelta(minutes=1), Boundary.COMPANY_IN, source_type="SECURITY_DB"), Contract("Company Time ES", ()), mapping_revision="test-r1", source_payload={}, cutover_after=AT)
        with pytest.raises(ContractError, match="blocked"):
            add(db, AT + timedelta(minutes=2), "work", Boundary.CELL_IN, WORK)


def test_cutover_default_off_and_does_not_replay_historical_facts(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        control = OracleActivitySettings(id=1)
        db.add(control)
        db.commit()
        assert not control.enabled and not control.transmission_enabled and not control.perimeter_transmission_enabled
        with pytest.raises(ContractError, match="reconciled"):
            activate_stream(db, "F1", "B1", effective_after=AT, mapping_revision="r1", reconciled=False)
        activate(db)
        with pytest.raises(ContractError, match="at or before"):
            add(db, AT, "old", Boundary.CELL_IN, WORK)
        assert db.scalar(select(OracleActivitySource.id)) is None


def test_cutover_refuses_to_reset_preserved_derived_history(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        stream = db.get(OracleActivityState, 1)
        stream.active_contract = "LEGACY"
        db.get(OracleActivitySettings, 1).enabled = False
        db.commit()
        with pytest.raises(ContractError, match="history cannot be reset"):
            activate_stream(db, "F1", "B1", effective_after=AT + timedelta(hours=1),
                            mapping_revision="test-r2", reconciled=True)


def test_cutover_supports_additional_streams_with_same_reviewed_boundary(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        stream = activate_stream(db, "F1", "B2", effective_after=AT,
                                 mapping_revision="test-r1", reconciled=True)
        db.commit()
        assert stream.active_contract == "DERIVED"


def test_source_and_outbox_persist_atomically_duplicates_are_noop_and_restart_safe(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        source, created = add(db, AT + timedelta(minutes=1), "punch-1", Boundary.CELL_IN, WORK)
        db.commit()
        assert created
        first_id = source.id
    with factory() as db:
        source, created = add(db, AT + timedelta(minutes=1), "punch-1", Boundary.CELL_IN, WORK)
        db.commit()
        assert not created and source.id == first_id
        assert len(db.scalars(select(OracleActivitySource)).all()) == 1
        messages = db.scalars(select(OracleActivityMessage).order_by(OracleActivityMessage.sequence)).all()
        assert len(messages) == 1
        assert messages[0].physical_event_id == "physical-punch-1"
        assert json.loads(json.dumps(messages[0].payload)) == messages[0].payload
        assert len(messages[0].payload["timeEvents"]) == 1
        assert messages[0].payload_sha256


def test_transition_freezes_out_before_in_same_timestamp_and_old_context(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        transition_at = AT + timedelta(minutes=2)
        add(db, transition_at, "p2", Boundary.CELL_OUT, BREAK)
        db.commit()
        rows = db.scalars(select(OracleActivityMessage).order_by(OracleActivityMessage.sequence)).all()
        assert [(row.direction, row.event_at.replace(tzinfo=timezone.utc)) for row in rows] == [
            ("IN", AT + timedelta(minutes=1)), ("OUT", transition_at), ("IN", transition_at),
        ]
        assert rows[1].payload["timeEvents"][0]["timeEventAttributes"][0]["value"] == WORK.payroll_type
        assert rows[2].payload["timeEvents"][0]["timeEventAttributes"][0]["value"] == BREAK.payroll_type
        assert rows[1].request_number != rows[2].request_number


def test_worker_is_default_off_and_blocks_later_messages_until_predecessor_sent(outbox_db, monkeypatch):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        add(db, AT + timedelta(minutes=2), "p2", Boundary.CELL_OUT, BREAK)
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", False)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", False)
    assert claim_next_activity_message(factory) is None
    with factory() as db:
        db.get(OracleActivitySettings, 1).transmission_enabled = True
        db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", True)
    first = claim_next_activity_message(factory)
    assert first is not None
    assert claim_next_activity_message(factory) is None
    with factory() as db:
        db.get(OracleActivityMessage, first).delivery_status = "SENT"
        db.commit()
    assert claim_next_activity_message(factory) is not None


def test_sequential_claims_are_mutually_exclusive_per_stream(outbox_db, monkeypatch):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        add(db, AT + timedelta(minutes=2), "p2", Boundary.CELL_OUT, BREAK)
        db.commit()
        db.get(OracleActivitySettings, 1).transmission_enabled = True
        db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", True)
    first = claim_next_activity_message(factory)
    second = claim_next_activity_message(factory)
    assert first is not None and second is None


def test_partial_outbox_failure_does_not_advance_to_later_message(outbox_db, monkeypatch):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        add(db, AT + timedelta(minutes=2), "p2", Boundary.CELL_OUT, BREAK)
        db.commit()
        db.get(OracleActivitySettings, 1).transmission_enabled = True
        db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", True)
    first = claim_next_activity_message(factory)
    assert first is not None
    delivery = DeliveryResult("REJECTED", False, False, 400, 2, {"requestNumber": "x", "timeEvents": [{}]},
                              {"error": "mock"}, "mock rejection")
    class MockClient:
        endpoint = "https://oracle.mock.invalid/events"
        def send_payload(self, _payload): return delivery
    deliver_activity_message(first, MockClient(), factory)
    assert claim_next_activity_message(factory) is None
    with factory() as db:
        rows = db.scalars(select(OracleActivityMessage).order_by(OracleActivityMessage.sequence)).all()
        assert [row.delivery_status for row in rows] == ["REJECTED", "PENDING", "PENDING"]


def test_worker_exception_after_claim_sets_unknown_and_preserves_attempt_count(outbox_db, monkeypatch):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        db.get(OracleActivitySettings, 1).transmission_enabled = True
        db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", True)
    class BrokenClient:
        endpoint = "https://oracle.mock.invalid/events"
        def send_payload(self, _payload): raise RuntimeError("connection vanished after request")
    assert worker_activity_cycle(BrokenClient(), factory)
    with factory() as db:
        message = db.scalar(select(OracleActivityMessage))
        assert message.delivery_status == "UNKNOWN"
        assert message.attempt_count == 1
        attempt = db.scalar(select(OracleActivityAttempt).where(OracleActivityAttempt.message_id == message.id))
        assert attempt.result == "UNKNOWN" and attempt.ambiguous
        assert attempt.request_payload == message.payload


@pytest.mark.parametrize(("result", "retryable", "ambiguous", "next_state"), [
    ("RETRY", True, False, "RETRY"),
    ("REJECTED", False, False, "REJECTED"),
    ("UNKNOWN", False, True, "UNKNOWN"),
    ("SENT", False, False, "SENT"),
])
def test_mocked_transport_records_individual_request_response_and_ids(
    outbox_db, monkeypatch, result, retryable, ambiguous, next_state,
):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        message = db.scalar(select(OracleActivityMessage))
        message.delivery_status = "SENDING"
        message.attempt_count = 1
        message_id = message.id
        db.commit()
    monkeypatch.setattr(worker.settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(worker.settings, "oracle_activity_transmission_enabled", True)
    with factory() as db:
        db.get(OracleActivitySettings, 1).transmission_enabled = True
        db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
        db.commit()
    delivery = DeliveryResult(
        result=result, retryable=retryable, ambiguous=ambiguous,
        status_code=201 if result == "SENT" else 503 if ambiguous else None,
        duration_ms=7, request_payload={"requestNumber": "same-id", "timeEvents": [{"x": 1}]},
        response_payload={"timeEventRequestId": "REQ-1", "timeEvents": [{"timeEventId": "EV-1"}]},
        error_message=None if result == "SENT" else "mock result",
        oracle_request_id="REQ-1" if result == "SENT" else None,
        oracle_event_id="EV-1" if result == "SENT" else None,
    )

    class MockClient:
        endpoint = "https://oracle.mock.invalid/events"
        def send_payload(self, payload):
            assert payload["requestNumber"]
            return delivery

    deliver_activity_message(message_id, MockClient(), factory)
    with factory() as db:
        message = db.get(OracleActivityMessage, message_id)
        attempt = db.scalar(select(OracleActivityAttempt).where(OracleActivityAttempt.message_id == message_id))
        assert message.delivery_status == next_state
        assert attempt.request_payload == delivery.request_payload
        assert attempt.response_payload == delivery.response_payload
        assert attempt.ambiguous is ambiguous
        assert attempt.retryable is retryable
        if result == "SENT":
            assert message.oracle_request_id == "REQ-1" and message.oracle_event_id == "EV-1"
        if result == "RETRY":
            assert message.next_attempt_at is not None
        else:
            assert message.next_attempt_at is None


def test_restart_recovery_marks_inflight_ambiguous_unknown_never_replayed(outbox_db):
    _, factory = outbox_db
    from app.core.config import settings
    settings.oracle_activity_transmission_enabled = True
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        message = db.scalar(select(OracleActivityMessage))
        message.delivery_status = "SENDING"
        message.next_attempt_at = datetime.now(timezone.utc) - timedelta(hours=1)
        db.commit()
    assert recover_stale_activity_messages(factory, 1) == 1
    with factory() as db:
        message = db.scalar(select(OracleActivityMessage))
        assert message.delivery_status == "UNKNOWN"
        assert message.next_attempt_at is None
        attempt = db.scalar(select(OracleActivityAttempt).where(OracleActivityAttempt.message_id == message.id))
        assert attempt.result == "UNKNOWN" and attempt.ambiguous
        assert attempt.request_payload == message.payload


def test_duplicate_source_fact_does_not_create_additional_messages(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        first, created = add(db, AT + timedelta(minutes=1), "same", Boundary.CELL_IN, WORK)
        db.commit()
        second, created_again = add(db, AT + timedelta(minutes=1), "same", Boundary.CELL_IN, WORK)
        db.commit()
        assert created and not created_again and first.id == second.id
        assert len(db.scalars(select(OracleActivitySource)).all()) == 1
        assert len(db.scalars(select(OracleActivityMessage)).all()) == 1


def test_disable_preserves_queue_and_prior_attempts(outbox_db):
    _, factory = outbox_db
    with factory() as db:
        activate(db)
        add(db, AT + timedelta(minutes=1), "p1", Boundary.CELL_IN, WORK)
        db.commit()
        before = db.scalar(select(OracleActivityMessage))
        message_id = before.id
        db.add(OracleActivityAttempt(message_id=message_id, attempt_number=1,
            started_at=AT, finished_at=AT, endpoint="mock", result="UNKNOWN", retryable=False,
            ambiguous=True, duration_ms=1, request_payload={"old": True}, response_payload=None))
        before.delivery_status = "UNKNOWN"
        db.commit()
        disable_activity_transmission(db)
        db.commit()
        assert db.get(OracleActivityMessage, message_id).delivery_status == "UNKNOWN"
        assert db.scalar(select(OracleActivityAttempt).where(OracleActivityAttempt.message_id == message_id)).request_payload == {"old": True}
