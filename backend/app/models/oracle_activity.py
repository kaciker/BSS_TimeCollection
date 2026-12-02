"""Immutable derived Oracle requests, their source ledger, and attempts."""
from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db.base import Base


class OracleActivitySource(Base):
    __tablename__ = "oracle_activity_sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    factory_code: Mapped[str] = mapped_column(String(64), nullable=False)
    badge: Mapped[str] = mapped_column(String(80), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(200), nullable=False)
    source_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    domain: Mapped[str] = mapped_column(String(16), nullable=False, default="WORKSTATION")
    mapping_revision: Mapped[str] = mapped_column(String(80), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    planning_status: Mapped[str] = mapped_column(String(16), nullable=False, default="PLANNED")
    block_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    outbox = relationship("OracleActivityMessage", back_populates="source", cascade="all, delete-orphan")
    __table_args__ = (
        UniqueConstraint("factory_code", "badge", "source_type", "source_id", name="uq_oracle_activity_source_identity"),
        UniqueConstraint("factory_code", "badge", "domain", "sequence", name="uq_oracle_activity_source_domain_sequence"),
        Index("ix_oracle_activity_source_stream", "factory_code", "badge", "source_at", "sequence"),
    )


class OracleActivityMessage(Base):
    __tablename__ = "oracle_activity_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("oracle_activity_sources.id", ondelete="RESTRICT"), nullable=False)
    physical_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    physical_perimeter_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    request_number: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    factory_code: Mapped[str] = mapped_column(String(64), nullable=False)
    badge: Mapped[str] = mapped_column(String(80), nullable=False)
    domain: Mapped[str] = mapped_column(String(16), nullable=False, default="WORKSTATION")
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mapping_revision: Mapped[str] = mapped_column(String(80), nullable=False)
    delivery_status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    oracle_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oracle_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source = relationship("OracleActivitySource", back_populates="outbox")
    attempts = relationship("OracleActivityAttempt", back_populates="message", cascade="all, delete-orphan")
    __table_args__ = (
        UniqueConstraint("source_id", "ordinal", name="uq_oracle_activity_source_ordinal"),
        UniqueConstraint("factory_code", "badge", "domain", "sequence", name="uq_oracle_activity_message_domain_sequence"),
        CheckConstraint("direction IN ('IN','OUT')", name="ck_oracle_activity_direction"),
        CheckConstraint("delivery_status IN ('PENDING','SENDING','RETRY','SENT','REJECTED','UNKNOWN')", name="ck_oracle_activity_status"),
        Index("ix_oracle_activity_delivery", "delivery_status", "next_attempt_at", "factory_code", "badge", "sequence"),
    )


class OracleActivityAttempt(Base):
    __tablename__ = "oracle_activity_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("oracle_activity_messages.id", ondelete="RESTRICT"), nullable=False, index=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ambiguous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    request_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    response_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    oracle_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oracle_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    message = relationship("OracleActivityMessage", back_populates="attempts")
    __table_args__ = (UniqueConstraint("message_id", "attempt_number", name="uq_oracle_activity_attempt_number"),)


class OracleActivityState(Base):
    __tablename__ = "oracle_activity_states"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    factory_code: Mapped[str] = mapped_column(String(64), nullable=False)
    badge: Mapped[str] = mapped_column(String(80), nullable=False)
    state_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    cutover_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    next_source_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    active_contract: Mapped[str] = mapped_column(String(16), nullable=False, default="LEGACY")
    blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    workstation_blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    company_blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    workstation_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    company_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    __table_args__ = (
        UniqueConstraint("factory_code", "badge", name="uq_oracle_activity_state_stream"),
        CheckConstraint("active_contract IN ('LEGACY','DERIVED')", name="ck_oracle_activity_contract"),
    )


class OracleActivitySettings(Base):
    __tablename__ = "oracle_activity_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    transmission_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    workstation_transmission_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    perimeter_transmission_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    mapping_revision: Mapped[str | None] = mapped_column(String(80), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cutover_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_oracle_activity_settings_singleton"),
    )


class OracleActivityAdminConfig(Base):
    __tablename__ = "oracle_activity_admin_config"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mapping_revision: Mapped[str] = mapped_column(String(80), nullable=False)
    mapping_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    company_time_reviewed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    review_reference: Mapped[str] = mapped_column(String(200), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(160), nullable=False)
    __table_args__ = (CheckConstraint("id = 1", name="ck_oracle_activity_admin_config_singleton"),)


class OracleActivityEligibility(Base):
    __tablename__ = "oracle_activity_eligibility"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    factory_code: Mapped[str] = mapped_column(String(64), nullable=False)
    badge: Mapped[str] = mapped_column(String(80), nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    review_reference: Mapped[str] = mapped_column(String(200), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(160), nullable=False)
    __table_args__ = (UniqueConstraint("factory_code", "badge", name="uq_oracle_activity_eligibility"),)


class OracleActivityLegacyDisposition(Base):
    __tablename__ = "oracle_activity_legacy_dispositions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("time_events.id", ondelete="RESTRICT"), unique=True, nullable=False)
    disposition: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    review_reference: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    resolution: Mapped[str | None] = mapped_column(String(24), nullable=True)
    resolution_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    resolution_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    __table_args__ = (CheckConstraint("disposition IN ('EXCLUDED_TEST','QUARANTINED_HISTORICAL','RECONCILIATION_HOLD')", name="ck_oracle_legacy_disposition"),)


class OracleActivityAudit(Base):
    __tablename__ = "oracle_activity_admin_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(160), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False)
