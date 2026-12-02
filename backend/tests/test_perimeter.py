"""Factory presence and cascade regression tests."""
import pytest
from sqlalchemy import select
from app.models.perimeter import FactoryPerimeterEvent
from app.models.oracle_activity import OracleActivityAdminConfig, OracleActivitySettings
from app.models.time_event import TimeEvent
from test_configuration import configured_terminal, activate_created_terminal
from test_monitoring import monitor


def scan(client, badge="RFID-0001"):
    return client.post("/api/v1/terminal/scan", json={"reporter_id": badge, "identification_method": "KEYPAD"})


def setup_factory(client):
    cell, payload = configured_terminal(client)
    gate = client.post("/api/v1/admin/terminals", json={**payload, "code": "GATE", "external_device_id": "GATE"}).json()
    assert client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_BOTH"}).status_code == 200
    result = client.put("/api/v1/admin/perimeter/ARGANDA", json={
        "enabled": True, "badge_source": "OPEN", "dedup_enabled": True,
        "dedup_seconds": 5, "auto_exit_action_code": "STOP",
    })
    assert result.status_code == 200, result.text
    return cell, gate


def test_perimeter_can_remain_enabled_without_automatic_cell_closure(monitor):
    client, db = monitor
    _, gate = setup_factory(client)
    saved = client.put("/api/v1/admin/perimeter/ARGANDA", json={
        "enabled": True, "badge_source": "OPEN", "dedup_enabled": False,
        "dedup_seconds": 5, "auto_cell_exit_enabled": False,
        "auto_exit_action_code": None,
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["auto_cell_exit_enabled"] is False
    activate_created_terminal(client, gate)
    assert scan(client).json()["flow"] == "FACTORY_ENTRY_RECORDED"
    cell = client.post('/api/v1/admin/terminals/CLOCK-A/provision').json()
    activate_created_terminal(client, cell)
    assert scan(client).json()["flow"] == "ENTRY_RECORDED"
    assert client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_EXIT"}).status_code == 200
    gate_exit = client.post('/api/v1/admin/terminals/GATE/provision').json()
    activate_created_terminal(client, gate_exit)
    assert scan(client).json()["flow"] == "FACTORY_EXIT_RECORDED"
    events = db.scalars(select(TimeEvent).order_by(TimeEvent.created_at)).all()
    assert [event.state_effect for event in events] == ["ENTER"]
    movement = db.scalars(select(FactoryPerimeterEvent).order_by(FactoryPerimeterEvent.event_datetime.desc())).first()
    assert movement.auto_cell_exit_event_id is None


@pytest.mark.parametrize(("gate_kind", "gate_name"), [
    ("mapping", "admin_mapping"),
    ("process", "oracle_activity_enabled"),
    ("process", "oracle_activity_transmission_enabled"),
    ("process", "oracle_activity_factory_perimeter_enabled"),
    ("database", "enabled"),
    ("database", "transmission_enabled"),
    ("database", "workstation_transmission_enabled"),
    ("database", "perimeter_transmission_enabled"),
])
def test_arganda_factory_out_keeps_workstation_exception_for_reconciliation(
    monitor, monkeypatch, gate_kind, gate_name,
):
    client, db = monitor
    cell, gate = setup_factory(client)
    token = client.post('/api/v1/admin/terminals/CLOCK-A/provision').json()['activation_token']
    assert client.post('/api/v1/terminal/activate', json={'token': token}).status_code == 200
    assert scan(client).status_code == 409
    activate_created_terminal(client, gate)
    assert scan(client).json()["flow"] == "FACTORY_ENTRY_RECORDED"
    assert db.scalars(select(TimeEvent)).all() == []
    token = client.post('/api/v1/admin/terminals/CLOCK-A/provision').json()['activation_token']
    assert client.post('/api/v1/terminal/activate', json={'token': token}).status_code == 200
    assert scan(client).json()["flow"] == "ENTRY_RECORDED"
    if gate_kind == "mapping":
        from datetime import datetime, timezone
        db.add(OracleActivityAdminConfig(
            id=1, mapping_revision="ARGANDA-TEST", mapping_json={},
            company_time_reviewed=False, review_reference="test",
            updated_at=datetime.now(timezone.utc), updated_by="test",
        ))
        db.commit()
    elif gate_kind == "process":
        from app.core.config import settings
        monkeypatch.setattr(settings, gate_name, True)
    else:
        control = db.get(OracleActivitySettings, 1) or OracleActivitySettings(id=1)
        setattr(control, gate_name, True)
        db.add(control)
        db.commit()
    token = client.post('/api/v1/admin/terminals/GATE/provision').json()['activation_token']
    assert client.post('/api/v1/terminal/activate', json={'token': token}).status_code == 200
    assert client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_EXIT"}).status_code == 200
    result = scan(client)
    assert result.status_code == 200, result.text
    assert result.json()["flow"] == "FACTORY_EXIT_RECORDED"
    events = db.scalars(select(TimeEvent).order_by(TimeEvent.created_at)).all()
    assert len(events) == 1
    assert [e.state_effect for e in events] == ["ENTER"]
    movement = db.scalars(select(FactoryPerimeterEvent).order_by(FactoryPerimeterEvent.event_datetime.desc())).first()
    assert movement.auto_cell_exit_event_id is None


def test_duplicate_and_open_uid(monitor):
    client, db = monitor
    cell, gate = setup_factory(client)
    client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_ENTER"})
    activate_created_terminal(client, gate)
    assert scan(client, "0000").json()["flow"] == "FACTORY_ENTRY_RECORDED"
    assert scan(client, "0000").json()["flow"] == "DUPLICATE_IGNORED"
    assert len(db.scalars(select(FactoryPerimeterEvent)).all()) == 1
    assert client.get("/api/v1/admin/perimeter/ARGANDA/presence").json()["inside"] == ["0000"]


def test_external_badge_source_not_activated(monitor):
    client, db = monitor
    configured_terminal(client)
    response = client.put("/api/v1/admin/perimeter/OTHER", json={
        "enabled": True, "badge_source": "EXTERNAL", "dedup_enabled": True,
        "dedup_seconds": 5, "auto_exit_action_code": "STOP",
    })
    assert response.status_code == 422
    assert client.get("/api/v1/admin/perimeter/ARGANDA").json()["enabled"] is False


def test_bidirectional_repeated_reads_do_not_toggle_presence(monitor):
    client, db = monitor
    _, gate = setup_factory(client)
    activate_created_terminal(client, gate)
    assert scan(client, "00001234").json()["flow"] == "FACTORY_ENTRY_RECORDED"
    assert scan(client, "00001234").json()["flow"] == "DUPLICATE_IGNORED"
    assert client.get("/api/v1/admin/perimeter/ARGANDA/presence").json()["inside"] == ["00001234"]
    assert len(db.scalars(select(FactoryPerimeterEvent)).all()) == 1


def test_arganda_model_b_factory_exit_does_not_close_cell_after_configuration_change(monitor, monkeypatch):
    from app.core.config import settings
    from app.models.terminal import Terminal
    client, db = monitor
    _, gate = setup_factory(client)
    activate_created_terminal(client, gate)
    assert scan(client).json()["flow"] == "FACTORY_ENTRY_RECORDED"
    token = client.post('/api/v1/admin/terminals/CLOCK-A/provision').json()['activation_token']
    client.post('/api/v1/terminal/activate', json={'token': token})
    assert scan(client).json()["flow"] == "ENTRY_RECORDED"
    monkeypatch.setattr(settings, "oracle_activity_enabled", True)
    entry = db.scalar(select(TimeEvent))
    cell = db.scalar(select(Terminal).where(Terminal.code == "CLOCK-A"))
    cell.external_device_id = "CHANGED"
    cell.oracle_attributes = {"Workshop": "Changed"}
    cell.project_line.active = False
    db.commit()
    client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_EXIT"})
    token = client.post('/api/v1/admin/terminals/GATE/provision').json()['activation_token']
    client.post('/api/v1/terminal/activate', json={'token': token})
    assert scan(client).json()["flow"] == "FACTORY_EXIT_RECORDED"
    events = db.scalars(select(TimeEvent).order_by(TimeEvent.created_at)).all()
    assert len(events) == 1
    assert events[0].id == entry.id
    assert events[0].state_effect == "ENTER"
    movement = db.scalars(select(FactoryPerimeterEvent).order_by(FactoryPerimeterEvent.event_datetime.desc())).first()
    assert movement.auto_cell_exit_event_id is None


def test_cascade_commit_failure_rolls_back_both_movements(monitor, monkeypatch):
    from sqlalchemy.orm import Session
    from app.services.event_service import scan as capture
    from app.domain.enums import IdentificationMethod
    import pytest
    client, db = monitor
    _, gate = setup_factory(client)
    activate_created_terminal(client, gate)
    scan(client)
    capture(db, 'CLOCK-A', 'RFID-0001', IdentificationMethod.KEYPAD)
    client.put("/api/v1/admin/perimeter/terminals/GATE/role", json={"factory_code": "ARGANDA", "role": "PERIMETER_EXIT"})
    def fail():
        raise RuntimeError("simulated commit failure")
    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", fail)
        with pytest.raises(RuntimeError):
            capture(db, 'GATE', 'RFID-0001', IdentificationMethod.KEYPAD)
        db.rollback()
    assert len(db.scalars(select(TimeEvent)).all()) == 1
    assert len(db.scalars(select(FactoryPerimeterEvent)).all()) == 1


def test_cell_duplicates_and_other_terminal_do_not_block_exit(monitor):
    from app.services.event_service import scan as capture, record_exit
    from app.domain.enums import IdentificationMethod as Method
    client, db = monitor
    _, gate = setup_factory(client)
    activate_created_terminal(client, gate)
    scan(client)
    assert capture(db, 'CLOCK-A', 'RFID-0001', Method.RFID).flow == 'ENTRY_RECORDED'
    assert capture(db, 'CLOCK-A', 'RFID-0001', Method.RFID).flow == 'DUPLICATE_IGNORED'
    assert record_exit(db, 'CLOCK-A', 'RFID-0001', Method.RFID, 'STOP').flow == 'EXIT_RECORDED'
    assert record_exit(db, 'CLOCK-A', 'RFID-0001', Method.RFID, 'STOP').flow == 'DUPLICATE_IGNORED'
    assert len(db.scalars(select(TimeEvent)).all()) == 2


def test_disabled_perimeter_preserves_legacy_cell_capture(monitor):
    from app.services.event_service import scan as capture, record_exit
    from app.domain.enums import IdentificationMethod as Method
    client, db = monitor
    configured_terminal(client)
    assert client.get('/api/v1/admin/perimeter/ARGANDA').json()['enabled'] is False
    assert capture(db, 'CLOCK-A', 'legacy', Method.KEYPAD).flow == 'ENTRY_RECORDED'
    assert capture(db, 'CLOCK-A', 'legacy', Method.KEYPAD).flow == 'EXIT_REQUIRED'
    assert record_exit(db, 'CLOCK-A', 'legacy', Method.KEYPAD, 'STOP').flow == 'EXIT_RECORDED'
    assert len(db.scalars(select(FactoryPerimeterEvent)).all()) == 0


def test_factory_presence_isolated_and_external_source_fails_closed(monitor):
    from app.models.perimeter import FactoryPerimeterSettings
    from app.services.event_service import scan as capture
    from app.domain.enums import IdentificationMethod as Method
    import pytest
    from fastapi import HTTPException
    client, db = monitor
    _, gate = setup_factory(client)
    activate_created_terminal(client, gate)
    scan(client, '0000')
    assert client.get('/api/v1/admin/perimeter/OTHER/presence').json()['inside'] == []
    config = db.get(FactoryPerimeterSettings, 'ARGANDA')
    config.badge_source = 'EXTERNAL'
    db.commit()
    with pytest.raises(HTTPException) as error:
        capture(db, 'CLOCK-A', '0000', Method.RFID)
    assert error.value.status_code == 503
    db.rollback()
    assert len(db.scalars(select(TimeEvent)).all()) == 0


def test_clone_preserves_factory_role_and_does_not_copy_identity(monitor):
    client, db = monitor
    _, gate = setup_factory(client)
    clone = client.post('/api/v1/admin/terminals/GATE/clone')
    assert clone.status_code == 201, clone.text
    assert clone.json()['factory_code'] == 'ARGANDA'
    assert clone.json()['terminal_role'] == 'PERIMETER_BOTH'
