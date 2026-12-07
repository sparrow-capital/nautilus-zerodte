"""Pre-trade gates: pure functions over a snapshot of facts. No engine, no clock, no I/O.

T5: every unknown is a rejection. A fact the strategy could not establish arrives as None and
breaches its rule; an exception while evaluating is itself a rejection. Comparisons are written
as "not <the healthy range>" so that NaN, which compares false to everything, also rejects.

Stage names, state names and rule names are written to the journal and read by reports, so
they are public API (hard rule 8).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum


class GateStage(StrEnum):
    # Gate stages, in evaluation order.
    SESSION = "SESSION"
    OPERATIONAL = "OPERATIONAL"
    LIQUIDITY = "LIQUIDITY"
    EDGE = "EDGE"
    GREEK = "GREEK"
    # Journal-only stages.
    RISK_ENGINE = "RISK_ENGINE"
    LIFECYCLE = "LIFECYCLE"
    FILL = "FILL"
    PNL = "PNL"


GATE_ORDER: tuple[GateStage, ...] = (
    GateStage.SESSION,
    GateStage.OPERATIONAL,
    GateStage.LIQUIDITY,
    GateStage.EDGE,
    GateStage.GREEK,
)


class StrategyState(StrEnum):
    FLAT = "Flat"
    EVALUATING = "Evaluating"
    PENDING_ENTRY = "PendingEntry"
    IN_POSITION = "InPosition"
    EXITING = "Exiting"


@dataclass(frozen=True, slots=True)
class GateLimits:
    min_edge_after_cost_bps: float
    max_leg_spread_pct: float
    min_hours_to_expiry: float
    max_hours_to_expiry: float
    max_quote_age_secs: float
    max_net_delta: float
    max_net_gamma: float
    max_net_vega: float
    max_premium_at_risk: float
    max_daily_loss: float
    max_entries_per_session: int


@dataclass(frozen=True, slots=True)
class GateInputs:
    """Everything the gates need, gathered by the strategy at one engine timestamp.

    None always means "could not be established" and always rejects.
    """

    hours_to_expiry: float | None = None
    entries_this_session: int = 0
    underlying_quote_age_secs: float | None = None
    chain_age_secs: float | None = None
    # True only if every leg has a fresh two-sided quote with size and fresh greeks.
    legs_available: bool = False
    vol_forecast: float | None = None
    # Realized PnL this session in the settlement currency, negative for a loss.
    session_realized_pnl: float | None = None
    # Widest (ask - bid) / mid across the legs.
    worst_leg_spread_pct: float | None = None
    # Smallest displayed size on the side we take, divided by the order quantity.
    min_size_ratio: float | None = None
    edge_after_cost_bps: float | None = None
    # Open position plus this intent: keys delta, gamma, vega.
    projected_greeks: Mapping[str, float] | None = None
    # Worst-case loss of the intent in the settlement currency: the long leg's premium, which
    # is what is lost if the short leg never fills and the long cannot be sold back.
    premium_at_risk: float | None = None


@dataclass(frozen=True, slots=True)
class GateResult:
    passed: bool
    failed_stage: GateStage | None = None
    breached_rules: tuple[str, ...] = field(default_factory=tuple)


def _session(i: GateInputs, lim: GateLimits) -> list[str]:
    breached: list[str] = []
    h = i.hours_to_expiry
    if h is None or not (lim.min_hours_to_expiry <= h <= lim.max_hours_to_expiry):
        breached.append("session_blackout")
    if not i.entries_this_session < lim.max_entries_per_session:
        breached.append("max_entries_per_session")
    return breached


def _operational(i: GateInputs, lim: GateLimits) -> list[str]:
    breached: list[str] = []
    age = i.underlying_quote_age_secs
    if age is None or not 0.0 <= age <= lim.max_quote_age_secs:
        breached.append("underlying_quote_stale")
    age = i.chain_age_secs
    if age is None or not 0.0 <= age <= lim.max_quote_age_secs:
        breached.append("chain_snapshot_stale")
    if not i.legs_available:
        breached.append("leg_data_unavailable")
    if i.vol_forecast is None or not 0.0 < i.vol_forecast < math.inf:
        breached.append("vol_forecast_unavailable")
    pnl = i.session_realized_pnl
    if pnl is None or not -lim.max_daily_loss < pnl < math.inf:
        breached.append("daily_loss_budget")
    return breached


def _liquidity(i: GateInputs, lim: GateLimits) -> list[str]:
    breached: list[str] = []
    spread = i.worst_leg_spread_pct
    if spread is None or not 0.0 <= spread <= lim.max_leg_spread_pct:
        breached.append("max_leg_spread_pct")
    ratio = i.min_size_ratio
    if ratio is None or not 1.0 <= ratio < math.inf:
        breached.append("min_displayed_size")
    return breached


def _edge(i: GateInputs, lim: GateLimits) -> list[str]:
    edge = i.edge_after_cost_bps
    if edge is None or not lim.min_edge_after_cost_bps <= edge < math.inf:
        return ["min_edge_after_cost_bps"]
    return []


def _greek(i: GateInputs, lim: GateLimits) -> list[str]:
    greeks = i.projected_greeks
    if greeks is None:
        return ["greeks_unknown"]
    breached: list[str] = []
    for name, cap in (
        ("delta", lim.max_net_delta),
        ("gamma", lim.max_net_gamma),
        ("vega", lim.max_net_vega),
    ):
        value = greeks.get(name)
        if value is None or not abs(value) <= cap:
            breached.append(f"max_net_{name}")
    premium = i.premium_at_risk
    if premium is None or not 0.0 < premium <= lim.max_premium_at_risk:
        breached.append("max_premium_at_risk")
    return breached


_STAGES = (
    (GateStage.SESSION, _session),
    (GateStage.OPERATIONAL, _operational),
    (GateStage.LIQUIDITY, _liquidity),
    (GateStage.EDGE, _edge),
    (GateStage.GREEK, _greek),
)


def evaluate_gates(inputs: GateInputs, limits: GateLimits) -> GateResult:
    """Run the stages in GATE_ORDER and stop at the first that fails.

    Later stages are not evaluated after a failure because their inputs may not exist (there is
    no edge to judge when the legs are unavailable). Every rule breached inside the failing
    stage is reported.
    """
    try:
        for stage, check in _STAGES:
            breached = check(inputs, limits)
            if breached:
                return GateResult(passed=False, failed_stage=stage, breached_rules=tuple(breached))
    except Exception as exc:  # noqa: BLE001 - T5: a gate that cannot run has not passed
        return GateResult(
            passed=False,
            failed_stage=GateStage.OPERATIONAL,
            breached_rules=(f"gate_exception:{type(exc).__name__}",),
        )
    return GateResult(passed=True)
