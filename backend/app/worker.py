import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update

from app.core.config import settings
from app.db.session import SessionLocal
from app.domain.enums import DeliveryStatus
from app.integrations.oracle.client import OracleClient
from app.models.time_event import TimeEvent
from app.models.oracle_activity import OracleActivityLegacyDisposition
from app.models.worker_runtime_metrics import WorkerRuntimeMetrics
from app.services.oracle_delivery import deliver_event
from app.services.oracle_readiness import is_oracle_ready
from app.services.oracle_mapping_recovery import recover_pending_action_mappings
from app.services.external_perimeter_sync import (
    reconcile_enabled_external_perimeters,
    sync_enabled_external_perimeters,
)
from app.services.factory_presence import reconcile_enabled_factory_presence
from app.services.person_identity import sync_enabled_person_badges

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("delivery-worker")


def update_runtime_metrics(
    *, process_started=False, heartbeat=False, successful_cycle=False, successful_delivery=False, db=None
) -> None:
    """Update the bounded singleton without storing worker or event identities."""
    now = datetime.now(timezone.utc)

    def apply(session):
        from sqlalchemy.dialects.postgresql import insert as postgres_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        values = {"id": 1, "process_started_at": now}
        if heartbeat:
            values["heartbeat_at"] = now
        if successful_cycle:
            values["last_successful_cycle_at"] = now
        if successful_delivery:
            values["last_successful_delivery_at"] = now
        insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
        statement = insert(WorkerRuntimeMetrics).values(**values)
        update_values = {
            key: getattr(statement.excluded, key)
            for key in values
            if key != "id" and (key != "process_started_at" or process_started)
        }
        session.execute(
            statement.on_conflict_do_update(index_elements=[WorkerRuntimeMetrics.id], set_=update_values)
        )

    if db is not None:
        apply(db)
        return
    with SessionLocal() as session:
        apply(session)
        session.commit()


def _heartbeat_loop(stop: threading.Event) -> None:
    interval = max(1, settings.worker_heartbeat_seconds)
    process_started = True
    while not stop.is_set():
        try:
            update_runtime_metrics(process_started=process_started, heartbeat=True)
            process_started = False
        except Exception:
            logger.warning("Worker heartbeat update failed")
        stop.wait(interval)


def recover_stale_events() -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.worker_stale_sending_seconds)
    with SessionLocal() as db:
        result = db.execute(
            update(TimeEvent)
            .where(TimeEvent.delivery_status == DeliveryStatus.SENDING.value)
            .where(TimeEvent.last_attempt_at < cutoff)
            .values(delivery_status=DeliveryStatus.UNKNOWN.value, next_attempt_at=None)
        )
        db.commit()
        if result.rowcount:
            logger.warning(
                "Marked %s stale SENDING event(s) as UNKNOWN; reconciliation is required before replay",
                result.rowcount,
            )


def claim_next_event() -> str | None:
    now = datetime.now(timezone.utc)
    allowlist_configured = bool(settings.oracle_delivery_event_allowlist.strip())
    allowed_event_ids = {
        value.strip() for value in settings.oracle_delivery_event_allowlist.split(",") if value.strip()
    }
    if allowlist_configured and not allowed_event_ids:
        return None
    with SessionLocal() as db:
        statement = (
            select(TimeEvent)
            .where(TimeEvent.delivery_contract == "LEGACY")
            .where(~TimeEvent.id.in_(select(OracleActivityLegacyDisposition.event_id).where(
                (OracleActivityLegacyDisposition.resolution.is_(None))
                | (OracleActivityLegacyDisposition.resolution != "RELEASE_TO_LEGACY_QUEUE")
            )))
            .where(TimeEvent.delivery_status.in_([DeliveryStatus.PENDING.value, DeliveryStatus.RETRY.value]))
            .where(or_(TimeEvent.next_attempt_at.is_(None), TimeEvent.next_attempt_at <= now))
            .order_by(TimeEvent.created_at)
            .with_only_columns(TimeEvent.id)
        )
        # No legacy replay or fallback inside a selected automatic factory.
        if settings.oracle_activity_automatic_factory.strip():
            from app.models.terminal import Terminal
            statement = statement.where(~TimeEvent.terminal_id.in_(
                select(Terminal.id).where(Terminal.factory_code == settings.oracle_activity_automatic_factory.strip())))
        if allowlist_configured:
            statement = statement.where(TimeEvent.id.in_(allowed_event_ids))
        elif settings.oracle_delivery_created_after.strip():
            statement = statement.where(TimeEvent.created_at >= _recovery_created_after())
        candidate_ids = db.scalars(statement).all()
        # Catalogue hierarchy validation lives in one shared service. Rows not
        # ready remain local and pending; the worker never claims them.
        event = None
        for candidate_id in candidate_ids:
            candidate = db.scalar(select(TimeEvent).where(TimeEvent.id == candidate_id).with_for_update(skip_locked=True))
            if (
                candidate is not None
                and candidate.delivery_contract == "LEGACY"
                and candidate.delivery_status in {DeliveryStatus.PENDING.value, DeliveryStatus.RETRY.value}
                and (candidate.next_attempt_at is None or candidate.next_attempt_at <= now)
                and is_oracle_ready(candidate, db)
            ):
                event = candidate
                break
        if event is None:
            return None
        event.delivery_status = DeliveryStatus.SENDING.value
        event.attempt_count += 1
        event.last_attempt_at = now
        event_id = event.id
        db.commit()
        return event_id


def _recovery_created_after() -> datetime:
    value = settings.oracle_delivery_created_after.strip()
    if not value:
        raise ValueError("Oracle recovery cutoff is not configured")
    try:
        cutoff = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("ORACLE_DELIVERY_CREATED_AFTER must be an ISO-8601 timestamp") from exc
    if cutoff.tzinfo is None:
        raise ValueError("Oracle recovery cutoff must include a timezone")
    return cutoff.astimezone(timezone.utc)


def deliver(event_id: str, client: OracleClient) -> None:
    deliver_event(event_id, client, session_factory=SessionLocal, metrics_callback=update_runtime_metrics)


def main() -> None:
    logger.info(
        "Delivery worker started; Oracle enabled=%s external perimeter sync=%ss person/badge sync=%ss",
        settings.oracle_enabled,
        settings.perimeter_external_sync_seconds,
        settings.person_badge_sync_seconds,
    )
    stop = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat_loop, args=(stop,), name="worker-heartbeat", daemon=True)
    heartbeat.start()
    next_external_sync = 0.0
    next_external_reconciliation = 0.0
    next_factory_presence_reconciliation = 0.0
    next_person_badge_sync = 0.0
    next_mapping_recovery = 0.0
    try:
        recover_stale_events()
        from app.services.oracle_activity_outbox import recover_stale_activity_messages
        recover_stale_activity_messages(SessionLocal, settings.worker_stale_sending_seconds)
        client = OracleClient()
        while True:
            now_monotonic = time.monotonic()

            # Refresh the local PERSON ID / reader / card mapping first so any
            # perimeter movement inserted in this cycle can freeze that identity.
            if now_monotonic >= next_person_badge_sync:
                try:
                    changes = sync_enabled_person_badges()
                    if changes:
                        logger.info("Recorded %s person/badge assignment change(s)", changes)
                except Exception:
                    logger.exception("Unhandled person/badge synchronization failure")
                next_person_badge_sync = now_monotonic + max(settings.person_badge_sync_seconds, 30.0)

            if now_monotonic >= next_external_sync:
                try:
                    mirrored = sync_enabled_external_perimeters()
                    if mirrored:
                        logger.info("Mirrored %s external perimeter movement(s)", mirrored)
                except Exception:
                    logger.exception("Unhandled external perimeter replication failure")
                next_external_sync = now_monotonic + max(settings.perimeter_external_sync_seconds, 5.0)

            if now_monotonic >= next_external_reconciliation:
                try:
                    repaired = reconcile_enabled_external_perimeters()
                    if repaired:
                        logger.info("Reconciled %s external perimeter state(s)", repaired)
                except Exception:
                    logger.exception("Unhandled external perimeter reconciliation failure")
                next_external_reconciliation = now_monotonic + 180.0

            if now_monotonic >= next_factory_presence_reconciliation:
                try:
                    changed = reconcile_enabled_factory_presence()
                    if changed:
                        logger.info("Updated %s authoritative factory presence projection row(s)", changed)
                except Exception:
                    logger.exception("Unhandled authoritative factory presence reconciliation failure")
                next_factory_presence_reconciliation = now_monotonic + 180.0

            # Mappings can be corrected by administrators at any time. Inspect only a
            # bounded indexed batch periodically, before the normal claim path.
            if now_monotonic >= next_mapping_recovery:
                try:
                    with SessionLocal() as db:
                        allowlist_configured = bool(settings.oracle_delivery_event_allowlist.strip())
                        allowed_event_ids = {
                            value.strip()
                            for value in settings.oracle_delivery_event_allowlist.split(",")
                            if value.strip()
                        }
                        cutoff = None if allowlist_configured else (
                            _recovery_created_after()
                            if settings.oracle_delivery_created_after.strip()
                            else None
                        )
                        repaired = recover_pending_action_mappings(
                            db,
                            event_ids=allowed_event_ids if allowlist_configured else None,
                            created_after=cutoff,
                        )
                        db.commit()
                    if repaired:
                        logger.info("Recovered %s pending event mapping(s); delivery remains a separate attempt", repaired)
                except Exception:
                    logger.exception("Oracle mapping recovery cycle failed")
                next_mapping_recovery = now_monotonic + 30.0

            # The derived sender is an independent route. It is inert unless
            # both code-level gates and the persisted operator control are ON.
            try:
                from app.services.oracle_activity_outbox import worker_activity_cycle
                # Drain a bounded batch before sleeping; shift changes must
                # not incur the polling delay for every individual request.
                for _ in range(max(1, settings.oracle_activity_batch_size)):
                    if not worker_activity_cycle(client, SessionLocal):
                        break
            except Exception:
                logger.exception("Derived Oracle activity worker cycle failed")

            if not settings.oracle_enabled:
                time.sleep(max(settings.worker_poll_seconds, 1.0))
                continue

            try:
                event_id = claim_next_event()
            except Exception:
                logger.exception("Worker queue cycle failed")
                time.sleep(settings.worker_poll_seconds)
                continue
            try:
                update_runtime_metrics(successful_cycle=True)
            except Exception:
                # Telemetry must never strand an event already claimed by the worker.
                logger.warning("Worker successful-cycle metric update failed")
            if event_id is None:
                time.sleep(settings.worker_poll_seconds)
                continue
            try:
                deliver(event_id, client)
            except Exception:
                logger.exception("Unhandled delivery failure for event=%s", event_id)
                with SessionLocal() as db:
                    event = db.get(TimeEvent, event_id)
                    if event and event.delivery_status == DeliveryStatus.SENDING.value:
                        event.delivery_status = DeliveryStatus.UNKNOWN.value
                        event.next_attempt_at = None
                        db.commit()
                        logger.warning(
                            "Marked event=%s as UNKNOWN after unhandled delivery failure; reconciliation is required before replay",
                            event.id,
                        )
    finally:
        stop.set()
        heartbeat.join(timeout=max(1, settings.worker_heartbeat_seconds))


if __name__ == "__main__":
    main()
