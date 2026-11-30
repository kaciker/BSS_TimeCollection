from datetime import datetime, timedelta, timezone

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


def test_complete_day_with_break_and_nonproductive_intervals():
    state, events = sequence([
        fact(0, Boundary.COMPANY_IN), fact(1, Boundary.CELL_IN, WORK),
        fact(2, Boundary.CELL_OUT, NONPROD), fact(3, Boundary.CELL_IN, WORK),
        fact(4, Boundary.CELL_OUT, BREAK), fact(5, Boundary.CELL_IN, WORK),
        fact(6, Boundary.CELL_OUT), fact(7, Boundary.COMPANY_OUT),
    ])
    assert types(events) == [
        ("IN", CONTRACT.company_payroll_type),
        ("IN", WORK.payroll_type), ("OUT", WORK.payroll_type),
        ("IN", NONPROD.payroll_type), ("OUT", NONPROD.payroll_type),
        ("IN", WORK.payroll_type), ("OUT", WORK.payroll_type),
        ("IN", BREAK.payroll_type), ("OUT", BREAK.payroll_type),
        ("IN", WORK.payroll_type), ("OUT", WORK.payroll_type),
        ("OUT", CONTRACT.company_payroll_type),
    ]
    assert not state.inside_company and state.activity is None and not state.inside_cell
    assert len({event.request_number for event in events}) == len(events)


def test_two_messages_share_boundary_timestamp_but_have_distinct_stable_numbers():
    state, _ = sequence([fact(0, Boundary.COMPANY_IN), fact(1, Boundary.CELL_IN, WORK)])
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
        fact(0, Boundary.COMPANY_IN), fact(1, Boundary.CELL_IN, WORK),
        fact(2, Boundary.CELL_OUT, BREAK), fact(3, Boundary.CELL_IN, other),
    ])
    assert dict(events[-2].attributes)["CELL"] == "TEST-CELL"
    assert dict(events[-1].attributes)["CELL"] == "OTHER-CELL"
    assert state.activity == other


def test_linked_auto_cell_exit_does_not_close_activity_twice():
    _, events = sequence([
        fact(0, Boundary.COMPANY_IN), fact(1, Boundary.CELL_IN, WORK),
        fact(2, Boundary.CELL_OUT), fact(2, Boundary.COMPANY_OUT),
    ])
    assert types(events)[-2:] == [("OUT", WORK.payroll_type), ("OUT", CONTRACT.company_payroll_type)]


def test_company_out_closes_open_break_without_opening_new_work():
    _, events = sequence([
        fact(0, Boundary.COMPANY_IN), fact(1, Boundary.CELL_IN, WORK),
        fact(2, Boundary.CELL_OUT, BREAK), fact(3, Boundary.COMPANY_OUT),
    ])
    assert types(events)[-2:] == [("OUT", BREAK.payroll_type), ("OUT", CONTRACT.company_payroll_type)]


@pytest.mark.parametrize("boundary,activity", [
    (Boundary.CELL_IN, WORK), (Boundary.CELL_OUT, BREAK),
    (Boundary.COMPANY_OUT, None),
])
def test_missing_company_entry_is_not_invented(boundary, activity):
    with pytest.raises(ContractError):
        plan_transition(State("TEST", "00123"), fact(1, boundary, activity), CONTRACT)


def test_duplicate_company_in_and_late_fact_are_rejected():
    state, _ = sequence([fact(1, Boundary.COMPANY_IN)])
    with pytest.raises(ContractError):
        plan_transition(state, fact(2, Boundary.COMPANY_IN), CONTRACT)
    with pytest.raises(ContractError):
        plan_transition(state, fact(0, Boundary.CELL_IN, WORK), CONTRACT)


def test_company_requires_explicit_mapping():
    with pytest.raises(ContractError):
        Contract("", ())
    with pytest.raises(ContractError):
        Contract("TEST", (("PayrollTimeType", "override"),))
