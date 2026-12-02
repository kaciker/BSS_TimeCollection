"""Deterministic, side-effect-free Oracle activity transition planner.

Planning is deterministic and side-effect free. Production callers must pass
a reconciled stream and an explicitly approved mapping revision.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256


class ContractError(ValueError):
    """An incomplete or contradictory source fact needs reconciliation."""


class Boundary(str, Enum):
    COMPANY_IN = "COMPANY_IN"
    COMPANY_OUT = "COMPANY_OUT"
    CELL_IN = "CELL_IN"
    CELL_OUT = "CELL_OUT"
    CELL_TRANSITION = "CELL_TRANSITION"


@dataclass(frozen=True)
class Activity:
    payroll_type: str
    work_area: str
    machine: str
    cell: str

    def __post_init__(self):
        for value in (self.payroll_type, self.work_area, self.machine, self.cell):
            if not isinstance(value, str) or not value.strip() or len(value) > 150:
                raise ContractError("Incomplete activity mapping")


@dataclass(frozen=True)
class Contract:
    # Reserved for a future perimeter contract. No company mapping is enabled.
    company_payroll_type: str | None = None
    company_attributes: tuple[tuple[str, str], ...] = ()
    source_id: str = "HUT_TCD_SUPP1"
    in_event: str = "HUT_TCD_SUPP1_IN_2"
    out_event: str = "HUT_TCD_SUPP1_OUT_2"

    def __post_init__(self):
        for value, limit in ((self.source_id, 40), (self.in_event, 40), (self.out_event, 40)):
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ContractError("Missing or invalid explicit Oracle mapping")
        if self.company_payroll_type is not None and (not self.company_payroll_type.strip() or len(self.company_payroll_type) > 150):
            raise ContractError("Invalid company PayrollTimeType")
        if self.in_event == self.out_event:
            raise ContractError("IN and OUT codes must be distinct")
        names = set()
        for name, value in self.company_attributes:
            if (not isinstance(name, str) or not name.strip()
                    or not isinstance(value, str) or not value
                    or len(name) > 240 or len(value) > 150
                    or name == "PayrollTimeType" or name in names):
                raise ContractError("Invalid company attribute")
            names.add(name)


@dataclass(frozen=True)
class State:
    # An explicitly reconciled worker/factory stream; never infer company
    # presence from a cell scan. A fresh stream begins outside the company.
    factory: str
    badge: str
    inside_company: bool = False
    activity: Activity | None = None
    inside_cell: bool = False
    last_at: datetime | None = None
    company_last_at: datetime | None = None


@dataclass(frozen=True)
class Fact:
    source_id: str
    factory: str
    badge: str
    at: datetime
    boundary: Boundary
    # CELL_IN opens the configured workshop activity. CELL_OUT opens the
    # explicit reason activity, or None for an approved end-work action.
    next_activity: Activity | None = None
    source_type: str = "TIME_EVENT"


@dataclass(frozen=True)
class PlannedEvent:
    request_number: str
    source_fact_id: str
    ordinal: int
    factory: str
    badge: str
    at: datetime
    direction: str
    payroll_type: str
    attributes: tuple[tuple[str, str], ...]
    source_id: str
    supplier_event: str
    domain: str = "WORKSTATION"

    def payload(self) -> dict:
        instant = self.at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return {
            "requestNumber": self.request_number,
            "sourceId": self.source_id,
            "requestTimestamp": instant,
            "timeEvents": [{
                "eventDateTime": instant,
                "supplierDeviceEvent": self.supplier_event,
                "reporterId": self.badge,
                "reporterIdType": "BADGE",
                "timeEventAttributes": [
                    {"name": "PayrollTimeType", "value": self.payroll_type},
                    *({"name": k, "value": v} for k, v in self.attributes),
                ],
            }],
        }


def _request_number(fact: Fact, ordinal: int) -> str:
    # Stable across attempts; distinct from legacy BSS request numbers.
    # The durable source ledger must prevent re-planning an existing fact.
    # Include source namespace as well as its stable identifier: cell UUIDs,
    # SECURITY_DB transactions and imported log keys have separate domains.
    key = "\x1f".join((fact.factory, fact.badge, fact.source_type, fact.source_id, str(ordinal)))
    return "BSS-ACT-" + sha256(key.encode("utf-8")).hexdigest()


def plan_transition(state: State, fact: Fact, contract: Contract, *,
                    prospective: bool = False) -> tuple[State, tuple[PlannedEvent, ...]]:
    """Return the next state and ordered, immutable requests; never send them.

    The caller must atomically persist the source-fact ledger, updated state,
    and ordered outbox. Missing/late facts must be reconciled, not guessed.
    """
    if (not isinstance(fact.source_id, str) or not fact.source_id.strip() or len(fact.source_id) > 200
            or not isinstance(fact.source_type, str) or not fact.source_type.strip() or len(fact.source_type) > 64
            or not isinstance(fact.factory, str) or not fact.factory.strip() or len(fact.factory) > 64
            or not isinstance(fact.boundary, Boundary)
            or not isinstance(fact.badge, str)
            or not fact.badge.strip() or len(fact.badge) > 80
            or (state.factory, state.badge) != (fact.factory, fact.badge)):
        raise ContractError("Unresolved identity or mismatched stream")
    if not isinstance(fact.at, datetime) or fact.at.tzinfo is None or fact.at.utcoffset() is None:
        raise ContractError("Timestamp requires a timezone")
    domain_last_at = state.company_last_at if fact.boundary in (Boundary.COMPANY_IN, Boundary.COMPANY_OUT) else state.last_at
    if domain_last_at is not None and (not isinstance(domain_last_at, datetime) or domain_last_at.tzinfo is None or domain_last_at.utcoffset() is None):
        raise ContractError("Opening state timestamp requires a timezone")
    if domain_last_at is not None and fact.at < domain_last_at:
        raise ContractError("Late source fact; reconcile before delivery")
    if state.inside_cell and state.activity is None:
        raise ContractError("Inconsistent opening state")

    events: list[PlannedEvent] = []
    company, activity, cell = state.inside_company, state.activity, state.inside_cell

    def emit(direction: str, current: Activity | None = None, domain: str = "WORKSTATION"):
        if current is None:
            if contract.company_payroll_type is None:
                raise ContractError("Factory perimeter transmission is disabled")
            payroll, attrs = contract.company_payroll_type, contract.company_attributes
        else:
            payroll = current.payroll_type
            attrs = (("WORK_AREA", current.work_area), ("MACHINE", current.machine), ("CELL", current.cell))
        ordinal = len(events) + 1
        events.append(PlannedEvent(
            _request_number(fact, ordinal), fact.source_id, ordinal, fact.factory, fact.badge,
            fact.at, direction, payroll, attrs, contract.source_id,
            contract.in_event if direction == "IN" else contract.out_event,
            domain,
        ))

    def close_activity(domain: str = "WORKSTATION"):
        nonlocal activity
        if activity is not None:
            emit("OUT", activity, domain)
            activity = None

    if fact.boundary == Boundary.COMPANY_IN:
        if company:
            if not prospective:
                raise ContractError("Company IN without preceding company OUT")
            # A repeated genuine IN is not another Oracle opening.
        else:
            emit("IN", domain="COMPANY")
            company = True
    elif fact.boundary == Boundary.CELL_IN:
        if cell or fact.next_activity is None:
            raise ContractError("Unexpected cell IN or missing activity mapping")
        close_activity()
        activity = fact.next_activity
        emit("IN", activity)
        cell = True
    elif fact.boundary in (Boundary.CELL_OUT, Boundary.CELL_TRANSITION):
        if not prospective and (not cell or activity is None):
            raise ContractError("Cell OUT without open cell activity")
        # At a prospective cutover an OUT may have no corresponding IN in
        # Oracle. Never manufacture it. A transition is nevertheless a real
        # opening of the selected new activity at this physical punch.
        close_activity()
        activity = fact.next_activity
        if activity is not None:
            emit("IN", activity)
        # Locally TRANSITION is an EXIT; a subsequent START_WORK closes the
        # reason activity and reopens workshop. Keep legacy fixtures intact.
        cell = not prospective and fact.boundary == Boundary.CELL_TRANSITION and activity is not None
    elif fact.boundary == Boundary.COMPANY_OUT:
        if not company:
            if not prospective:
                raise ContractError("Company OUT without preceding company IN")
        else:
            emit("OUT", domain="COMPANY")
            company = False
    else:
        raise ContractError("Unsupported source boundary")

    return State(fact.factory, fact.badge, company, activity, cell,
                 fact.at if fact.boundary not in (Boundary.COMPANY_IN, Boundary.COMPANY_OUT) else state.last_at,
                 fact.at if fact.boundary in (Boundary.COMPANY_IN, Boundary.COMPANY_OUT) else state.company_last_at), tuple(events)
