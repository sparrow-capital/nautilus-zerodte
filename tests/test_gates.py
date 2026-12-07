"""Pre-trade gates: every unknown rejects (T5), every limit trips exactly at its boundary."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields, replace
from functools import partial
from math import inf, nan, nextafter
from typing import Any

import pytest

from nautilus_zerodte.gates import (
    GATE_ORDER,
    GateInputs,
    GateLimits,
    GateResult,
    StrategyState,
    evaluate_gates,
)
from nautilus_zerodte.gates import GateStage as S

LIMITS = GateLimits(
    min_edge_after_cost_bps=10.0,
    max_leg_spread_pct=0.25,
    min_hours_to_expiry=1.0,
    max_hours_to_expiry=8.0,
    max_quote_age_secs=10.0,
    max_net_delta=0.5,
    max_net_gamma=0.01,
    max_net_vega=50.0,
    max_premium_at_risk=0.005,
    max_daily_loss=0.01,
    max_entries_per_session=2,
)
GREEKS = {"delta": 0.1, "gamma": 0.001, "vega": 5.0}
# Each input: a value that passes with room to spare, then the stage and rule it breaches when
# it is unknown or NaN.
INPUTS = {
    "hours_to_expiry": (4.0, S.SESSION, "session_blackout"),
    "entries_this_session": (0, S.SESSION, "max_entries_per_session"),
    "underlying_quote_age_secs": (1.0, S.OPERATIONAL, "underlying_quote_stale"),
    "chain_age_secs": (1.0, S.OPERATIONAL, "chain_snapshot_stale"),
    "legs_available": (True, S.OPERATIONAL, "leg_data_unavailable"),
    "vol_forecast": (0.6, S.OPERATIONAL, "vol_forecast_unavailable"),
    "session_realized_pnl": (0.0, S.OPERATIONAL, "daily_loss_budget"),
    "worst_leg_spread_pct": (0.05, S.LIQUIDITY, "max_leg_spread_pct"),
    "min_size_ratio": (3.0, S.LIQUIDITY, "min_displayed_size"),
    "edge_after_cost_bps": (50.0, S.EDGE, "min_edge_after_cost_bps"),
    "projected_greeks": (GREEKS, S.GREEK, "greeks_unknown"),
    "premium_at_risk": (0.001, S.GREEK, "max_premium_at_risk"),
}
RULES = {field: (stage, rule) for field, (_, stage, rule) in INPUTS.items()}
# `healthy(field=value)` is the passing inputs with some replaced.
healthy = partial(replace, GateInputs(**{field: ok for field, (ok, _, _) in INPUTS.items()}))
# None means "could not be established"; for the legs that is False, which is also the default.
UNKNOWN = {f.name: f.default for f in fields(GateInputs) if f.default is None or f.default is False}
NUMERIC = sorted(set(RULES) - {"legs_available", "projected_greeks"})


def assert_rejects(inputs: GateInputs, stage: S, *rules: str) -> None:
    assert evaluate_gates(inputs, LIMITS) == GateResult(False, stage, rules)


def check(field: str, *, ok: tuple[Any, ...], bad: tuple[Any, ...]) -> None:
    """`field` passes at every `ok` value and breaches its own rule at every `bad` one."""
    for value in ok:
        assert evaluate_gates(healthy(**{field: value}), LIMITS) == GateResult(True), value
    for value in bad:
        assert_rejects(healthy(**{field: value}), *RULES[field])


def test_public_names_are_pinned() -> None:
    # Hard rule 8: these strings are in every journal, so a rename must fail here.
    stages = ["SESSION", "OPERATIONAL", "LIQUIDITY", "EDGE", "GREEK"]
    assert [stage.value for stage in GATE_ORDER] == stages
    assert {stage.value for stage in S} == {*stages, "RISK_ENGINE", "LIFECYCLE", "FILL", "PNL"}
    states = {"Flat", "Evaluating", "PendingEntry", "InPosition", "Exiting"}
    assert {state.value for state in StrategyState} == states


def test_healthy_inputs_pass_and_inputs_with_nothing_established_reject() -> None:
    assert evaluate_gates(healthy(), LIMITS) == GateResult(passed=True)
    assert_rejects(GateInputs(), S.SESSION, "session_blackout")
    with pytest.raises(FrozenInstanceError):  # a verdict cannot be flipped after the fact
        evaluate_gates(GateInputs(), LIMITS).passed = True  # type: ignore[misc]


@pytest.mark.parametrize("field", UNKNOWN)
def test_unknown_input_rejects(field: str) -> None:
    assert_rejects(healthy(**{field: UNKNOWN[field]}), *RULES[field])


@pytest.mark.parametrize("field", NUMERIC)
def test_nan_input_rejects(field: str) -> None:
    # NaN compares false to everything, so a check written as `x > limit` would pass it.
    assert_rejects(healthy(**{field: nan}), *RULES[field])


def test_every_input_has_an_unknown_and_a_nan_case() -> None:
    # Guard the guard: a new input must arrive with a row in INPUTS and an unknown default.
    assert set(RULES) == {f.name for f in fields(GateInputs)}
    assert set(UNKNOWN) == set(RULES) - {"entries_this_session"}


@pytest.mark.parametrize("name", GREEKS)
def test_a_missing_unknown_or_nan_greek_rejects(name: str) -> None:
    missing = {k: v for k, v in GREEKS.items() if k != name}
    for greeks in (missing, {**GREEKS, name: None}, {**GREEKS, name: nan}):
        assert_rejects(healthy(projected_greeks=greeks), S.GREEK, f"max_net_{name}")


# --- each limit trips exactly at its boundary ---


def test_session_window_passes_at_its_bounds_and_rejects_just_outside() -> None:
    lo, hi = LIMITS.min_hours_to_expiry, LIMITS.max_hours_to_expiry
    check("hours_to_expiry", ok=(lo, hi), bad=(nextafter(lo, -inf), nextafter(hi, inf), -0.5))


def test_max_entries_per_session_stops_the_next_entry() -> None:
    cap = LIMITS.max_entries_per_session
    check("entries_this_session", ok=(cap - 1,), bad=(cap, cap + 1))


@pytest.mark.parametrize("field", ["underlying_quote_age_secs", "chain_age_secs"])
def test_stale_data_rejects_just_past_the_age_limit(field: str) -> None:
    # A negative age is data stamped in the future: a clock fault, not fresh data.
    limit = LIMITS.max_quote_age_secs
    check(field, ok=(0.0, limit), bad=(nextafter(limit, inf), nextafter(0.0, -inf)))


def test_daily_loss_budget_stops_new_entries_at_the_limit() -> None:
    limit = -LIMITS.max_daily_loss
    bad = (limit, nextafter(limit, -inf), -inf, inf)
    check("session_realized_pnl", ok=(nextafter(limit, inf),), bad=bad)


@pytest.mark.parametrize("name", GREEKS)
@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_net_greek_beyond_its_cap_rejects_on_either_side(name: str, sign: float) -> None:
    cap = getattr(LIMITS, f"max_net_{name}")
    at_cap, beyond = ({**GREEKS, name: sign * x} for x in (cap, nextafter(cap, inf)))
    assert evaluate_gates(healthy(projected_greeks=at_cap), LIMITS).passed
    assert_rejects(healthy(projected_greeks=beyond), S.GREEK, f"max_net_{name}")


def test_premium_at_risk_above_the_cap_rejects() -> None:
    # Nor may it be zero or negative: a debit that costs nothing is a pricing fault.
    cap = LIMITS.max_premium_at_risk
    check("premium_at_risk", ok=(nextafter(0.0, inf), cap), bad=(nextafter(cap, inf), 0.0, -0.001))


@pytest.mark.parametrize(
    ("field", "ok", "bad"),
    [
        ("vol_forecast", (nextafter(0.0, inf),), (0.0, -0.3, inf)),
        ("worst_leg_spread_pct", (0.0, 0.25), (nextafter(0.25, inf), nextafter(0.0, -inf))),
        ("min_size_ratio", (1.0,), (nextafter(1.0, -inf),)),
        ("edge_after_cost_bps", (10.0,), (nextafter(10.0, -inf), inf)),
    ],
)
def test_limit_passes_at_its_bound_and_rejects_just_past_it(field: str, ok: Any, bad: Any) -> None:
    check(field, ok=ok, bad=bad)


# --- stage order ---

# Every rule of each stage, in the order reported, when nothing the stage reads is established.
STAGE_RULES = {
    S.SESSION: "session_blackout max_entries_per_session",
    S.OPERATIONAL: "underlying_quote_stale chain_snapshot_stale leg_data_unavailable "
    "vol_forecast_unavailable daily_loss_budget",
    S.LIQUIDITY: "max_leg_spread_pct min_displayed_size",
    S.EDGE: "min_edge_after_cost_bps",
    S.GREEK: "max_net_delta max_net_gamma max_net_vega max_premium_at_risk",
}


def test_only_the_first_failing_stage_is_reported_with_every_rule_it_breached() -> None:
    assert tuple(STAGE_RULES) == GATE_ORDER
    # Empty greeks rather than none, so that each greek's own rule is reported.
    broken = {**UNKNOWN, "entries_this_session": 2, "projected_greeks": {}}
    for stage, rules in STAGE_RULES.items():
        assert_rejects(healthy(**broken), stage, *rules.split())
        # Heal this stage; every later one is still broken.
        broken = {field: v for field, v in broken.items() if RULES[field][0] is not stage}


def test_exception_during_evaluation_is_a_rejection_not_a_raise() -> None:
    # T5: a gate that cannot run has not passed. An input of the wrong type is a rule that
    # cannot be evaluated, whichever stage reads it.
    wrong = {"hours_to_expiry": "soon", "entries_this_session": None, "edge_after_cost_bps": "x"}
    for field, value in wrong.items():
        assert_rejects(healthy(**{field: value}), S.OPERATIONAL, "gate_exception:TypeError")
    for greeks, error in (({**GREEKS, "vega": "small"}, "TypeError"), (3.0, "AttributeError")):
        assert_rejects(healthy(projected_greeks=greeks), S.OPERATIONAL, f"gate_exception:{error}")
