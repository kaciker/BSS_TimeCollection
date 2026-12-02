"""PostgreSQL locking and schema persistence for Oracle activity delivery."""
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.oracle_activity import OracleActivityAdminConfig, OracleActivityEligibility, OracleActivityAttempt, OracleActivityMessage, OracleActivitySettings, OracleActivitySource, OracleActivityState
from app.services.oracle_activity_outbox import (
    activate_stream, claim_next_activity_message, plan_source_fact,
    recover_stale_activity_messages,
)
from app.services.oracle_activity_planner import Activity, Boundary, Contract, Fact

pytestmark = pytest.mark.skipif(not os.environ.get("ACTIVITY_TEST_DATABASE_URL"), reason="Requires isolated PostgreSQL")


def migrate(url):
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_postgresql_activity_ledger_and_concurrent_duplicate_source_lock(monkeypatch):
    url = make_url(os.environ["ACTIVITY_TEST_DATABASE_URL"])
    assert url.database == "bss_activity_test", "Only the isolated activity test database is allowed"
    monkeypatch.setattr(settings, "oracle_activity_enabled", True)
    monkeypatch.setattr(settings, "oracle_activity_transmission_enabled", False)
    admin = create_engine(url)
    schema = "activity_test_" + uuid4().hex
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    test_url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(test_url, pool_size=12, max_overflow=0)
    at = datetime(2026, 11, 27, 7, tzinfo=timezone.utc)
    activity = Activity("Test Work", "439", "4391", "54T")
    contract = Contract(None, ())
    try:
        migrate(test_url)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_model_b_admin_workflow"
        with Session(engine) as db:
            db.add(OracleActivityAdminConfig(id=1, mapping_revision="pg-test-r1", mapping_json={"company_payroll_type":"Company Time ES","workstation_actions":{}}, company_time_reviewed=True, review_reference="synthetic fixture", updated_at=at, updated_by="test"))
            db.add(OracleActivityEligibility(factory_code="F1", badge="B1", eligible=True, review_reference="synthetic fixture", updated_at=at, updated_by="test"))
            db.flush()
            activate_stream(db, "F1", "B1", effective_after=at, mapping_revision="pg-test-r1", reconciled=True,
                            workstation=True, company=True)
            db.commit()
        barrier = Barrier(8)
        def submit(_):
            with Session(engine) as db:
                barrier.wait()
                plan_source_fact(
                    db, Fact("same-source", "F1", "B1", at + timedelta(minutes=1), Boundary.CELL_IN, activity),
                    contract, mapping_revision="pg-test-r1", source_payload={"fixture": "synthetic"},
                    cutover_after=at,
                )
                db.commit()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(submit, range(8)))
        with Session(engine) as db:
            assert len(db.scalars(select(OracleActivitySource)).all()) == 1
            assert len(db.scalars(select(OracleActivityMessage)).all()) == 1

        # Company and workstation have independent source clocks and delivery
        # order. A delayed perimeter import after workstation capture remains
        # valid and preserves the canonical BADGE identity.
        monkeypatch.setattr(settings, "oracle_activity_factory_perimeter_enabled", True)
        company = Contract("Company Time ES", ())
        with Session(engine) as db:
            plan_source_fact(
                db, Fact("company-in", "F1", "B1", at + timedelta(seconds=30), Boundary.COMPANY_IN,
                         source_type="SQLSERVER_SECURITY_DB"),
                company, mapping_revision="pg-test-r1", source_payload={"canonical_badge": "B1"}, cutover_after=at,
            )
            db.commit()
        with Session(engine) as db:
            company_rows = db.scalars(select(OracleActivityMessage).where(
                OracleActivityMessage.domain == "COMPANY")).all()
            assert len(company_rows) == 1
            payload = company_rows[0].payload["timeEvents"][0]
            assert payload["reporterId"] == "B1"
            assert payload["timeEventAttributes"] == [{"name": "PayrollTimeType", "value": "Company Time ES"}]

        # Independent real PostgreSQL connections exercise the atomic claim
        # and per-stream predecessor guard. Exactly one worker can claim the
        # first message while the second remains behind it.
        with Session(engine) as db:
            stream = db.scalar(select(OracleActivityState).where(
                OracleActivityState.factory_code == "F1", OracleActivityState.badge == "B1",
            ))
            # Add a second distinct fact/message in the same stream.
            plan_source_fact(
                db, Fact("second-source", "F1", "B1", at + timedelta(minutes=2), Boundary.CELL_OUT, None),
                contract, mapping_revision="pg-test-r1", source_payload={"fixture": "synthetic"},
                cutover_after=at,
            )
            db.get(OracleActivitySettings, 1).transmission_enabled = True
            db.get(OracleActivitySettings, 1).workstation_transmission_enabled = True
            db.commit()
        monkeypatch.setattr(settings, "oracle_activity_transmission_enabled", True)
        barrier = Barrier(8)
        def claim(_):
            barrier.wait()
            return claim_next_activity_message(lambda: Session(engine))
        with ThreadPoolExecutor(max_workers=8) as pool:
            claimed = list(pool.map(claim, range(8)))
        assert len([value for value in claimed if value is not None]) == 1
        with Session(engine) as db:
            # Company is intentionally an independent pending stream.  Assert
            # claim/recovery only over the workstation domain: it must still
            # serialize its own predecessor and cannot be overtaken.
            messages = db.scalars(select(OracleActivityMessage).where(
                OracleActivityMessage.domain == "WORKSTATION"
            ).order_by(OracleActivityMessage.sequence)).all()
            assert [message.delivery_status for message in messages] == ["SENDING", "PENDING"]
            messages[0].next_attempt_at = datetime.now(timezone.utc) - timedelta(hours=1)
            db.commit()

        # Recovery is also transactional on the migrated PostgreSQL schema:
        # an interrupted send is quarantined as UNKNOWN, audited once, and
        # cannot allow a later message in its stream to overtake it.
        assert recover_stale_activity_messages(lambda: Session(engine), stale_seconds=1) == 1
        with Session(engine) as db:
            messages = db.scalars(select(OracleActivityMessage).where(
                OracleActivityMessage.domain == "WORKSTATION"
            ).order_by(OracleActivityMessage.sequence)).all()
            assert [message.delivery_status for message in messages] == ["UNKNOWN", "PENDING"]
            attempt = db.scalar(select(OracleActivityAttempt).where(
                OracleActivityAttempt.message_id == messages[0].id,
            ))
            assert attempt is not None and attempt.result == "UNKNOWN" and attempt.ambiguous
        assert claim_next_activity_message(lambda: Session(engine)) is None

        # New canonical employee has no eligibility or state. Concurrent
        # first facts must create exactly one stream and one immutable request.
        from app.services.oracle_activity_outbox import automatic_stream
        monkeypatch.setattr(settings, "oracle_activity_automatic_factory", "F2")
        monkeypatch.setattr(settings, "oracle_activity_automatic_cutover", at.isoformat())
        barrier = Barrier(8)
        def new_worker(_):
            with Session(engine, autoflush=False) as db:
                barrier.wait()
                fact_at = at + timedelta(minutes=3)
                stream, control, cutoff = automatic_stream(db, "F2", "NEW", fact_at, "WORKSTATION")
                plan_source_fact(db, Fact("same-auto", "F2", "NEW", fact_at, Boundary.CELL_IN, activity),
                    contract, mapping_revision=control.mapping_revision, source_payload={},
                    cutover_after=cutoff, automatic=True)
                db.commit()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(new_worker, range(8)))
        with Session(engine, autoflush=False) as db:
            fact_at = at + timedelta(minutes=4)
            stream, control, cutoff = automatic_stream(db, "F2", "NEW", fact_at, "WORKSTATION")
            plan_source_fact(db, Fact("break-auto", "F2", "NEW", fact_at, Boundary.CELL_TRANSITION,
                Activity("Break ES", "439", "4391", "54T")), contract,
                mapping_revision=control.mapping_revision, source_payload={}, cutover_after=cutoff,
                automatic=True)
            db.commit()
            rows = db.scalars(select(OracleActivityMessage).where(
                OracleActivityMessage.factory_code == "F2").order_by(OracleActivityMessage.sequence)).all()
            assert [row.sequence for row in rows] == [1, 2, 3]
            assert [row.direction for row in rows] == ["IN", "OUT", "IN"]
            assert db.scalar(select(OracleActivityEligibility.id).where(
                OracleActivityEligibility.factory_code == "F2")) is None
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
