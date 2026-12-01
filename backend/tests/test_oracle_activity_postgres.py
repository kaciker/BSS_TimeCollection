"""PostgreSQL locking and schema persistence for Oracle activity delivery."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.db.base import Base
from app.core.config import settings
from app.models.oracle_activity import OracleActivityMessage, OracleActivitySettings, OracleActivitySource, OracleActivityState
from app.services.oracle_activity_outbox import activate_stream, claim_next_activity_message, plan_source_fact
from app.services.oracle_activity_planner import Activity, Boundary, Contract, Fact

pytestmark = pytest.mark.skipif(not os.environ.get("ACTIVITY_TEST_DATABASE_URL"), reason="Requires isolated PostgreSQL")


def test_postgresql_activity_ledger_and_concurrent_duplicate_source_lock():
    url = make_url(os.environ["ACTIVITY_TEST_DATABASE_URL"])
    assert url.database == "bss_activity_test", "Only the isolated activity test database is allowed"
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
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO oracle_activity_settings (id,enabled,transmission_enabled,perimeter_transmission_enabled) VALUES (1,true,false,false)"))
        with Session(engine) as db:
            activate_stream(db, "F1", "B1", effective_after=at, mapping_revision="pg-test-r1", reconciled=True)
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
            db.commit()
        old_planner = settings.oracle_activity_enabled
        old_sender = settings.oracle_activity_transmission_enabled
        settings.oracle_activity_enabled = True
        settings.oracle_activity_transmission_enabled = True
        try:
            barrier = Barrier(8)
            def claim(_):
                barrier.wait()
                return claim_next_activity_message(lambda: Session(engine))
            with ThreadPoolExecutor(max_workers=8) as pool:
                claimed = list(pool.map(claim, range(8)))
            assert len([value for value in claimed if value is not None]) == 1
            with Session(engine) as db:
                messages = db.scalars(select(OracleActivityMessage).order_by(OracleActivityMessage.sequence)).all()
                assert [message.delivery_status for message in messages] == ["SENDING", "PENDING"]
        finally:
            settings.oracle_activity_enabled = old_planner
            settings.oracle_activity_transmission_enabled = old_sender
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
