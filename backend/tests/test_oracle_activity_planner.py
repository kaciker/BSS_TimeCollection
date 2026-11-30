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
    with pytest.raises(ContractError):
        Contract("TEST", ((None, "x"),))


def test_contract_rejects_invalid_source_namespace_and_timestamp_state():
    with pytest.raises(ContractError):
        plan_transition(
            State("TEST", "00123"),
            Fact("fact", "TEST", "00123", START, Boundary.COMPANY_IN, source_type=""),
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


def test_production_fixture_runs_through_isolated_planner_with_perimeter_boundaries():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    contract = Contract("SYNTHETIC COMPANY PRESENCE", ())
    by_payroll = {
        "Workshop Entry ES": WORK,
        "Non-productive time ES": NONPROD,
        "Break ES": BREAK,
    }
    for employee in fixture["employees"][:4]:
        badge = f"TEST-BADGE-{employee['person_id']}"
        state = State("ARGANDA", badge)
        all_events = []
        first_in = next(row for row in employee["perimeter_events"] if row[1] == "ENTER")
        at = datetime.fromisoformat(f"2026-11-27T{first_in[0]}+00:00")
        state, generated = plan_transition(
            state,
            Fact("perimeter-in", "ARGANDA", badge, at, Boundary.COMPANY_IN, source_type="SECURITY_DB"),
            contract,
        )
        all_events.extend(generated)

        for index, (time_text, action, effect, payroll) in enumerate(employee["cell_events"]):
            at = datetime.fromisoformat(f"2026-11-27T{time_text}+00:00")
            if effect == "ENTER":
                boundary, activity = Boundary.CELL_IN, by_payroll[payroll]
            else:
                boundary = Boundary.CELL_OUT
                activity = None if action in {"END_WORK", "Salida directa - No cell envent"} else by_payroll[payroll]
            state, generated = plan_transition(
                state,
                Fact(f"cell-{employee['person_id']}-{index}", "ARGANDA", badge, at, boundary, activity),
                contract,
            )
            all_events.extend(generated)

        final_exit = next(row for row in employee["perimeter_events"] if row[1] == "EXIT")
        at = datetime.fromisoformat(f"2026-11-27T{final_exit[0]}+00:00")
        state, generated = plan_transition(
            state,
            Fact("perimeter-out", "ARGANDA", badge, at, Boundary.COMPANY_OUT, source_type="SECURITY_DB"),
            contract,
        )
        all_events.extend(generated)
        assert not state.inside_company and not state.inside_cell and state.activity is None
        assert all(event.badge == badge for event in all_events)
        assert all(event.payload()["timeEvents"][0]["reporterIdType"] == "BADGE" for event in all_events)
        assert [event.at for event in all_events] == sorted(event.at for event in all_events)
        assert all_events[0].direction == "IN" and all_events[0].payroll_type == "SYNTHETIC COMPANY PRESENCE"
        assert all_events[-1].direction == "OUT" and all_events[-1].payroll_type == "SYNTHETIC COMPANY PRESENCE"


def test_production_fixture_marks_perimeter_chatter_for_quarantine():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/oracle_activity/production_20261127_selected.json").read_text()
    )
    employee = fixture["employees"][4]
    assert employee["person_id"] == "16178"
    assert employee["quarantined"] is True
    assert "Repeated short perimeter transitions" in employee["exception"]


def test_request_number_includes_source_namespace():
    time_fact = fact(1, Boundary.COMPANY_IN)
    perimeter_fact = Fact(
        time_fact.source_id, time_fact.factory, time_fact.badge, time_fact.at,
        time_fact.boundary, source_type="SECURITY_DB",
    )
    assert _request_for_test(time_fact) != _request_for_test(perimeter_fact)


def _request_for_test(item):
    # Compare the emitted stable IDs through the pure planner.
    _, events = plan_transition(State(item.factory, item.badge), item, CONTRACT)
    return events[0].request_number
