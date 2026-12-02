from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from app.services.oracle_activity_planner import (
    Activity, Boundary, Contract, ContractError, Fact, State, plan_transition,
)

WORK = Activity("Workshop Entry ES", "439", "4391", "TEST-CELL")
BREAK = Activity("Break ES", "439", "4391", "TEST-CELL")
NONPROD = Activity("Non-productive time ES", "439", "4391", "TEST-CELL")
# Synthetic perimeter mapping only; no production company code is assumed.
CONTRACT = Contract("TEST company presence", ())
START = datetime(2026, 11, 27, 6, tzinfo=timezone.utc)


def fact(n, boundary, activity=None):
    return Fact(f"synthetic-{n}", "TEST", "00123", START + timedelta(minutes=n),
                boundary, activity)


def sequence(facts):
    state = State("TEST", "00123")
    all_events = []
    for item in facts:
        state, events = plan_transition(state, item, CONTRACT)
        all_events.extend(events)
    return state, all_events


def types(events):
    return [(event.direction, event.payroll_type) for event in events]


def test_seven_physical_punches_produce_exactly_thirteen_messages():
    # Dominik's November 27 fixture: the first seven physical cell punches
    # alternate work/reason/work/reason/work/break/work. Every one of the six
    # transitions closes the previous interval before opening the next.
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    employee = fixture["employees"][0]
    mapping = {"Workshop Entry ES": WORK, "Non-productive time ES": NONPROD, "Break ES": BREAK}
    state = State("ARGANDA", f"TEST-BADGE-{employee['person_id']}")
    events = []
    selected = employee["cell_events"][:7]
    for index, (time_text, action, effect, payroll) in enumerate(selected):
        at = datetime.fromisoformat(f"2026-11-27T{time_text}+00:00")
        boundary = Boundary.CELL_IN if effect == "ENTER" else Boundary.CELL_OUT
        next_activity = mapping[payroll]
        state, planned = plan_transition(
            state, Fact(f"fixture-{index}", "ARGANDA", state.badge, at, boundary, next_activity), CONTRACT,
        )
        events.extend(planned)
    assert len(selected) == 7
    assert len(events) == 13
    assert [event.direction for event in events] == [
        "IN", "OUT", "IN", "OUT", "IN", "OUT", "IN",
        "OUT", "IN", "OUT", "IN", "OUT", "IN",
    ]
    assert [event.payroll_type for event in events] == [
        "Workshop Entry ES", "Workshop Entry ES", "Non-productive time ES",
        "Non-productive time ES", "Workshop Entry ES", "Workshop Entry ES",
        "Non-productive time ES", "Non-productive time ES", "Workshop Entry ES",
        "Workshop Entry ES", "Break ES", "Break ES", "Workshop Entry ES",
    ]
    for physical_index in range(1, len(selected)):
        # Every scan after the initial opening creates OUT then IN at precisely
        # the source punch timestamp.
        punch_at = datetime.fromisoformat(f"2026-11-27T{selected[physical_index][0]}+00:00")
        pair = events[1 + 2 * (physical_index - 1): 3 + 2 * (physical_index - 1)]
        assert [item.direction for item in pair] == ["OUT", "IN"]
        assert pair[0].at == pair[1].at == punch_at
    assert events[0].at == datetime.fromisoformat(f"2026-11-27T{selected[0][0]}+00:00")
    assert all(event.payload()["timeEvents"][0]["reporterIdType"] == "BADGE" for event in events)
    assert len({event.request_number for event in events}) == 13


def test_company_out_does_not_close_an_open_workstation_activity():
    state, _ = plan_transition(State("TEST", "00123"), fact(0, Boundary.COMPANY_IN), CONTRACT)
    state, opened = plan_transition(state, fact(1, Boundary.CELL_IN, WORK), CONTRACT)
    state, closed = plan_transition(state, fact(2, Boundary.COMPANY_OUT), CONTRACT)
    assert types(opened) == [("IN", "Workshop Entry ES")]
    assert types(closed) == [("OUT", "TEST company presence")]
    assert state.inside_cell and state.activity == WORK
    assert not state.inside_company
    assert len({event.request_number for event in opened + closed}) == 2


def test_two_messages_share_boundary_timestamp_but_have_distinct_stable_numbers():
    state, _ = sequence([fact(1, Boundary.CELL_IN, WORK)])
    boundary = fact(2, Boundary.CELL_OUT, BREAK)
    _, events = plan_transition(state, boundary, CONTRACT)
    _, repeat = plan_transition(state, boundary, CONTRACT)
    assert events == repeat
    assert events[0].at == events[1].at
    assert [e.ordinal for e in events] == [1, 2]
    assert events[0].request_number != events[1].request_number
    for event in events:
        payload = event.payload()
        assert len(payload["requestNumber"]) <= 80
        assert payload["timeEvents"][0]["reporterId"] == "00123"
        assert payload["timeEvents"][0]["reporterIdType"] == "BADGE"
        assert payload["timeEvents"][0]["eventDateTime"] == payload["requestTimestamp"]
        assert payload["timeEvents"][0]["supplierDeviceEvent"] == (
            CONTRACT.in_event if event.direction == "IN" else CONTRACT.out_event
        )


def test_return_to_different_cell_closes_old_context():
    other = Activity("Workshop Entry ES", "439", "4392", "OTHER-CELL")
    state, events = sequence([
        fact(1, Boundary.CELL_IN, WORK), fact(2, Boundary.CELL_OUT, BREAK),
        fact(3, Boundary.CELL_IN, other),
    ])
    assert dict(events[-2].attributes)["CELL"] == "TEST-CELL"
    assert dict(events[-1].attributes)["CELL"] == "OTHER-CELL"
    assert state.activity == other


def test_company_boundaries_are_independent_and_have_only_payroll_type():
    state, entered = plan_transition(State("TEST", "00123"), fact(1, Boundary.COMPANY_IN), CONTRACT)
    state, exited = plan_transition(state, fact(2, Boundary.COMPANY_OUT), CONTRACT)
    assert [(event.direction, event.payroll_type, event.attributes) for event in entered + exited] == [
        ("IN", "TEST company presence", ()), ("OUT", "TEST company presence", ()),
    ]


def test_cell_exit_without_open_activity_is_rejected():
    with pytest.raises(ContractError):
        plan_transition(State("TEST", "00123"), fact(1, Boundary.CELL_OUT, BREAK), CONTRACT)


def test_late_fact_is_rejected():
    state, _ = sequence([fact(2, Boundary.CELL_IN, WORK)])
    with pytest.raises(ContractError):
        plan_transition(state, fact(1, Boundary.CELL_OUT, BREAK), CONTRACT)


def test_company_perimeter_contract_requires_explicit_mapping():
    contract = Contract(None, ())
    with pytest.raises(ContractError, match="Factory perimeter"):
        plan_transition(State("TEST", "00123"), fact(1, Boundary.COMPANY_IN), contract)
    with pytest.raises(ContractError):
        Contract("", ())
    with pytest.raises(ContractError):
        Contract("TEST", (("PayrollTimeType", "override"),))
    with pytest.raises(ContractError):
        Contract("TEST", ((None, "x"),))


def test_contract_rejects_invalid_source_namespace_and_timestamp_state():
    with pytest.raises(ContractError):
        plan_transition(
            State("TEST", "00123"),
            Fact("fact", "TEST", "00123", START, Boundary.CELL_IN, WORK, source_type=""),
            CONTRACT,
        )
    with pytest.raises(ContractError):
        plan_transition(
            State("TEST", "00123", inside_company=True, last_at=datetime(2026, 11, 27, 5)),
            fact(1, Boundary.CELL_IN, WORK),
            CONTRACT,
        )


def test_production_fixture_cell_interval_pairing_preserves_recorded_boundaries():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    contract = CONTRACT
    for employee in fixture["employees"][:4]:
        facts = employee["cell_events"]
        # Production capture facts are one event per existing interval
        # boundary. Every adjacent pair must already alternate ENTER/EXIT.
        effects = [row[2] for row in facts]
        assert effects[0] == "ENTER"
        assert all(left != right for left, right in zip(effects, effects[1:]))
        # The proposal derives an OUT for each open activity before it can
        # emit the next IN; the source event time remains the exact boundary.
        proposed = []
        activity = None
        for at, action, effect, payroll in facts:
            if effect == "ENTER":
                assert activity is None
                activity = payroll
                proposed.append((at, "IN", activity, action))
            else:
                assert activity is not None
                proposed.append((at, "OUT", activity, action))
                activity = None
        assert activity is None
        assert len(proposed) == len(facts)
        assert [event[0] for event in proposed] == [fact_row[0] for fact_row in facts]
        assert all(event[2] for event in proposed)
        assert employee["existing_delivery"]["cell_events"] == len(facts)


def test_model_b_complete_shift_produces_sixteen_requests():
    company = Contract("Company Time ES", ())
    work = Activity("Workshop Entry ES", "439", "4391", "54T")
    nonproductive = Activity("Non-productive time ES", "439", "4391", "54T")
    pause = Activity("Break ES", "439", "4391", "54T")
    local = [
        ("2026-12-02T06:21:00+00:00", Boundary.COMPANY_IN, None),
        ("2026-12-02T06:42:21+00:00", Boundary.CELL_IN, work),
        ("2026-12-02T08:20:57+00:00", Boundary.CELL_TRANSITION, nonproductive),
        ("2026-12-02T08:30:20+00:00", Boundary.CELL_TRANSITION, work),
        ("2026-12-02T09:29:01+00:00", Boundary.CELL_TRANSITION, nonproductive),
        ("2026-12-02T09:29:14+00:00", Boundary.CELL_TRANSITION, work),
        ("2026-12-02T10:13:49+00:00", Boundary.CELL_TRANSITION, pause),
        ("2026-12-02T10:30:13+00:00", Boundary.CELL_TRANSITION, work),
        ("2026-12-02T16:15:00+00:00", Boundary.CELL_OUT, None),
        ("2026-12-02T16:21:00+00:00", Boundary.COMPANY_OUT, None),
    ]
    state, events = State("ARGANDA", "2946"), []
    for number, (at, boundary, next_activity) in enumerate(local):
        state, planned = plan_transition(state, Fact(str(number), "ARGANDA", "2946", datetime.fromisoformat(at), boundary, next_activity), company)
        events.extend(planned)
    assert len(events) == 16
    assert [(event.direction, event.payroll_type) for event in events[:2]] == [("IN", "Company Time ES"), ("IN", "Workshop Entry ES")]
    assert events[-1].direction == "OUT" and events[-1].payroll_type == "Company Time ES"
    assert all(not event.attributes for event in (events[0], events[-1]))


def test_fixture_acceptance_keeps_company_and_workstation_independent():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    assert fixture["employees"][0]["existing_delivery"]["cell_events"] == 8
    _, company = plan_transition(State("ARGANDA", "TEST-BADGE"), Fact("local-gate", "ARGANDA", "TEST-BADGE", START, Boundary.COMPANY_IN, source_type="SECURITY_DB"), CONTRACT)
    assert company[0].attributes == ()


def test_production_fixture_marks_perimeter_chatter_for_quarantine():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    employee = fixture["employees"][4]
    assert employee["person_id"] == "16178"
    assert employee["quarantined"] is True
    assert "Repeated short perimeter transitions" in employee["exception"]


def test_request_number_includes_source_namespace():
    time_fact = fact(1, Boundary.CELL_IN, WORK)
    perimeter_fact = Fact(
        time_fact.source_id, time_fact.factory, time_fact.badge, time_fact.at,
        time_fact.boundary, WORK, source_type="SECURITY_DB",
    )
    assert _request_for_test(time_fact) != _request_for_test(perimeter_fact)


def _request_for_test(item):
    # Compare the emitted stable IDs through the pure planner.
    _, events = plan_transition(State(item.factory, item.badge), item, CONTRACT)
    return events[0].request_number
