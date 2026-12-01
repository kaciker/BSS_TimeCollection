from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.admin import EventRead


class EventSnapshot(EventRead):
    model_config = ConfigDict(from_attributes=True)
    event_kind: str = "CELL"
    factory_code: str | None = None
    correlation_id: str | None = None
    auto_cell_exit_event_id: str | None = None
    source_event_datetime: datetime | None = None
    effective_event_datetime: datetime | None = None
    source_clock_offset_minutes: int | None = None
    terminal_id: int
    action_id: int | None
    request_number: str | None = None
    device_id: str | None = None
    supplier_device_event: str | None = None
    reporter_id_type: str | None = None
    identification_method: str | None = None
    event_timezone: str
    oracle_attributes: dict[str, Any]
    oracle_payroll_time_type: str | None = None
    oracle_mapping_error: str | None = None
    created_at: datetime
    next_attempt_at: datetime | None
    last_attempt_at: datetime | None


class AttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    event_id: str
    attempt_number: int
    started_at: datetime
    finished_at: datetime
    endpoint: str
    http_status: int | None
    result: str
    duration_ms: int
    request_payload: dict[str, Any]
    response_payload: Any | None
    error_message: str | None


class EventPage(BaseModel):
    items: list[EventSnapshot]
    total: int


class CardState(BaseModel):
    reporter_id: str
    source_person_id: str | None = None
    person_id: str | None = None
    credential_id: str | None = None
    worker_state: str
    factory_code: str | None = None
    factory_state: str | None = None
    factory_verified_at: datetime | None = None
    factory_movement_at: datetime | None = None
    factory_resolution: str | None = None
    factory_reason: str | None = None
    event: EventSnapshot


class CardPage(BaseModel):
    factory_perimeter_enabled: bool = False
    items: list[CardState]
    total: int


class AttemptSummary(AttemptRead):
    reporter_id: str
    terminal_code: str


class AttemptPage(BaseModel):
    items: list[AttemptSummary]
    total: int


class ActivityAttemptRead(BaseModel):
    id: int
    attempt_number: int
    started_at: datetime
    finished_at: datetime
    endpoint: str
    http_status: int | None
    result: str
    retryable: bool
    ambiguous: bool
    duration_ms: int
    request_payload: dict[str, Any]
    response_payload: Any | None
    error_message: str | None
    oracle_request_id: str | None
    oracle_event_id: str | None


class ActivityMessageRead(BaseModel):
    id: int
    request_number: str
    sequence: int
    ordinal: int
    direction: str
    event_at: datetime
    delivery_status: str
    attempt_count: int
    payload: dict[str, Any]
    payload_sha256: str
    mapping_revision: str
    oracle_request_id: str | None
    oracle_event_id: str | None
    attempts: list[ActivityAttemptRead]


class EventDetail(BaseModel):
    event: EventSnapshot
    attempts: list[AttemptRead]
    oracle_enabled: bool
    oracle_payload_preview: dict[str, Any] | None
    oracle_mapping_error: str | None = None
    derived_messages: list[ActivityMessageRead] = Field(default_factory=list)
