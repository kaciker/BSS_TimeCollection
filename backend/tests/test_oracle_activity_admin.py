from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.action import Action
from app.models.factory import Factory
from app.models.oracle_activity import OracleActivityAdminConfig, OracleActivityEligibility, OracleActivityLegacyDisposition, OracleActivitySettings, OracleActivityState
from app.models.oracle_catalogue import OraclePayrollTimeType
from app.models.person_badge_assignment import PersonBadgeAssignment
from app.models.terminal import Terminal
from app.models.time_event import TimeEvent
from app.services.oracle_activity_outbox import activate_stream, plan_source_fact
from app.services.oracle_activity_planner import Boundary, Contract, ContractError, Fact

CUTOFF = datetime(2026, 11, 6, 13, tzinfo=timezone.utc)
AT = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


@pytest.fixture
def admin_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine, expire_on_commit=False)
    db.add(Factory(code="ARGANDA", name="ARGANDA", active=True))
    db.add(OracleActivitySettings(id=1))
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(settings, "oracle_activity_enabled", False)
    monkeypatch.setattr(settings, "oracle_activity_transmission_enabled", False)
    monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", False)
    with TestClient(app) as client:
        yield client, db
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def make_event(db, ident, created, event_at=None, *, person="B1", status="PENDING", attempts=0):
    terminal = db.scalar(select(Terminal).where(Terminal.code == "T0007"))
    if terminal is None:
        terminal = Terminal(code="T0007", name="POC", external_device_id="D-POC", factory_code="ARGANDA", terminal_role="CELL")
        db.add(terminal)
        db.flush()
    row = TimeEvent(id=ident, request_number=f"R-{ident}", terminal_id=terminal.id, action_id=1,
        terminal_code=terminal.code, device_id=terminal.external_device_id, action_code="START_WORK",
        action_label="Start", supplier_device_event="BSS-IN", oracle_supplier_event="HUT_TCD_SUPP1_IN_2",
        state_effect="ENTER", reporter_id=person or "unknown", reporter_id_type="BADGE", identification_method="KEYPAD",
        person_id=person, oracle_reporter_id=person, oracle_reporter_id_type="BADGE", event_datetime=event_at or created,
        event_timezone="UTC", oracle_attributes={}, delivery_contract="LEGACY", delivery_status=status,
        attempt_count=attempts, created_at=created)
    db.add(row)
    db.flush()
    return row


def configure_activation(db, *, eligible=True, company_reviewed=False):
    db.add(OracleActivityAdminConfig(id=1, mapping_revision="r1", mapping_json={"workstation_actions": {"START_WORK":{"mode":"ENTER","payroll_time_type":"Workshop Entry ES"}}, "company_payroll_type": "Company Time ES"}, company_time_reviewed=company_reviewed, review_reference="review", updated_at=AT, updated_by="admin"))
    db.add(OracleActivityEligibility(factory_code="ARGANDA", badge="B1", eligible=eligible, review_reference="roster", updated_at=AT, updated_by="admin"))
    db.flush()


def test_admin_endpoints_require_configured_admin_auth(admin_db):
    client, _ = admin_db
    previous = app.state.admin_authentication_provider
    app.state.admin_authentication_provider = None
    try:
        response = client.get("/api/v1/admin/oracle-activity/candidates")
        assert response.status_code == 503
    finally:
        app.state.admin_authentication_provider = previous


@pytest.mark.parametrize(("disposition", "created", "event_at", "expected"), [
    ("EXCLUDED_TEST", CUTOFF.replace(year=2026, month=11, day=5), CUTOFF.replace(year=2026, month=11, day=5), 200),
    ("QUARANTINED_HISTORICAL", datetime(2026, 11, 17, tzinfo=timezone.utc), CUTOFF.replace(year=2026, month=11, day=5), 200),
    ("RECONCILIATION_HOLD", AT, AT, 200),
    ("EXCLUDED_TEST", AT, AT, 422),
])
def test_legacy_disposition_is_bounded_and_never_rewrites_status(admin_db, disposition, created, event_at, expected):
    client, db = admin_db
    event = make_event(db, "evt", created, event_at)
    db.commit()
    response = client.post("/api/v1/admin/oracle-activity/legacy/dispositions", json={
        "event_id": event.id, "disposition": disposition,
        "reason": "Reviewed operational disposition", "review_reference": "OPS-1",
    })
    assert response.status_code == expected, response.text
    if expected == 200:
        db.refresh(event)
        assert event.delivery_status == "PENDING" and event.attempt_count == 0
        row = db.scalar(select(OracleActivityLegacyDisposition).where(OracleActivityLegacyDisposition.event_id == event.id))
        assert row is not None
        if disposition in {"EXCLUDED_TEST", "QUARANTINED_HISTORICAL"}:
            assert row.resolution == "KEEP_QUARANTINED"


def test_operational_hold_blocks_activation_until_audited_release(admin_db):
    client, db = admin_db
    configure_activation(db)
    event = make_event(db, "evt", AT, person="B1")
    db.add(OracleActivityLegacyDisposition(event_id=event.id, disposition="RECONCILIATION_HOLD", reason="Needs review", review_reference="OPS", created_at=AT, created_by="admin"))
    db.commit()
    payload = {"mapping_revision":"r1", "review_reference":"OPS", "cutover_after":"2026-12-02T12:00:00Z", "workstation":True}
    response = client.post("/api/v1/admin/oracle-activity/streams/ARGANDA/B1/activate", json=payload)
    assert response.status_code == 409
    response = client.post("/api/v1/admin/oracle-activity/legacy/dispositions/evt/resolve", json={
        "resolution":"RELEASE_TO_LEGACY_QUEUE", "reason":"Disposition reviewed for explicit legacy replay", "review_reference":"OPS-2", "replay_approval_reference":"REPLAY-APPROVAL-1"})
    assert response.status_code == 200
    response = client.post("/api/v1/admin/oracle-activity/streams/ARGANDA/B1/activate", json=payload)
    assert response.status_code == 409  # released queue row still blocks until sent/reconciled


def test_activation_separates_domains_and_keeps_transmission_off(admin_db):
    client, db = admin_db
    configure_activation(db, company_reviewed=True)
    event = make_event(db, "excluded", CUTOFF.replace(day=5), CUTOFF.replace(day=5))
    db.add(OracleActivityLegacyDisposition(event_id=event.id, disposition="EXCLUDED_TEST", reason="test exclusion", review_reference="TEST", created_at=AT, created_by="admin", resolution="KEEP_QUARANTINED", resolution_reason="test", resolution_reference="TEST", resolved_at=AT, resolved_by="admin"))
    db.commit()
    response = client.post("/api/v1/admin/oracle-activity/streams/ARGANDA/B1/activate", json={
        "mapping_revision":"r1", "review_reference":"OPS", "cutover_after":"2026-12-02T12:00:00+00:00", "workstation":True,
        "workstation_inside":False})
    assert response.status_code == 200, response.text
    stream = db.scalar(select(OracleActivityState))
    control = db.get(OracleActivitySettings, 1)
    assert stream.workstation_active and not stream.company_active
    assert not control.transmission_enabled and not control.workstation_transmission_enabled and not control.perimeter_transmission_enabled


def test_ambiguous_legacy_delivery_cannot_be_dispositioned(admin_db):
    client, db = admin_db
    event = make_event(db, "unknown", AT, status="UNKNOWN", attempts=1)
    db.commit()
    response = client.post("/api/v1/admin/oracle-activity/legacy/dispositions", json={
        "event_id":event.id, "disposition":"RECONCILIATION_HOLD", "reason":"Must reconcile delivery", "review_reference":"OPS"})
    assert response.status_code == 409


@pytest.mark.parametrize(("disposition", "created", "event_at"), [
    ("EXCLUDED_TEST", CUTOFF.replace(day=5), CUTOFF.replace(day=5)),
    ("QUARANTINED_HISTORICAL", datetime(2026, 11, 17, tzinfo=timezone.utc), CUTOFF.replace(day=5)),
])
def test_disposition_requires_one_explicit_event_id_and_rejects_batch_payload(admin_db, disposition, created, event_at):
    client, db = admin_db
    make_event(db, "matching-row", created, event_at)
    db.commit()
    response = client.post("/api/v1/admin/oracle-activity/legacy/dispositions", json={
        "event_ids": ["matching-row"], "disposition": disposition,
        "reason": "A reviewed reason for this exact record", "review_reference": "OPS-EXACT",
    })
    assert response.status_code == 422
    assert db.scalar(select(OracleActivityLegacyDisposition.id)) is None
