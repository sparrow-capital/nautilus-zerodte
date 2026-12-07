"""One profile, one schema. A profile is a single YAML file; nothing is layered or merged.

Unknown keys are errors: a typo in a risk limit must not silently fall back to a default.
Nothing venue-specific has a default here (hard rule 1); it comes from the profile.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

LIVE_ENV_VAR = "ZERODTE_ALLOW_LIVE"
RUNS_DIR_ENV_VAR = "ZERODTE_RUNS_DIR"

STRATEGY_PATH = "nautilus_zerodte.strategy:ZeroDteStrategy"
STRATEGY_CONFIG_PATH = "nautilus_zerodte.strategy:ZeroDteStrategyConfig"


class _Strict(BaseModel):
    # No inf/nan: `max_daily_loss: .inf` is a disabled guardrail that looks like a limit.
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class MarketConfig(_Strict):
    venue: str
    # Instrument whose quotes feed the volatility forecast.
    underlying_id: str
    # The option series is every option on this underlying, settled in this currency, at the
    # nearest unexpired expiry in the cache. No expiry date or hour is configured.
    option_underlying: str
    option_settlement: str


class StructureConfig(_Strict):
    # Debit call vertical: long the strike nearest the underlying, short the strike this far above.
    strike_width: float = Field(gt=0)
    order_qty: float = Field(gt=0)
    chain_snapshot_interval_ms: int = Field(default=1000, gt=0)


class GatesConfig(_Strict):
    min_edge_after_cost_bps: float
    max_leg_spread_pct: float = Field(gt=0)
    min_hours_to_expiry: float = Field(ge=0)
    max_hours_to_expiry: float = Field(gt=0)
    # Underlying quote and chain snapshot: these tick constantly, so seconds.
    max_quote_age_secs: float = Field(gt=0)
    # An option quote only updates when its book changes, so a quiet strike is legitimately
    # older. Greeks tick with the index and are the per-leg liveness check.
    max_leg_quote_age_secs: float = Field(gt=0)
    max_greeks_age_secs: float = Field(gt=0)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> GatesConfig:
        if self.min_hours_to_expiry > self.max_hours_to_expiry:
            msg = "min_hours_to_expiry must not exceed max_hours_to_expiry"
            raise ValueError(msg)
        return self


class RiskConfig(_Strict):
    # Caps on the position's net greeks after the intended trade, in the venue's units.
    max_net_delta: float = Field(gt=0)
    max_net_gamma: float = Field(gt=0)
    max_net_vega: float = Field(gt=0)
    # Settlement-currency amounts.
    max_premium_at_risk: float = Field(gt=0)
    max_daily_loss: float = Field(gt=0)
    max_entries_per_session: int = Field(default=1, ge=1)


class ExitConfig(_Strict):
    # Fractions of the entry debit.
    take_profit_pct: float = Field(gt=0)
    stop_loss_pct: float = Field(gt=0, le=1)
    flatten_minutes_before_expiry: int = Field(gt=0)


class VolConfig(_Strict):
    sample_secs: int = Field(default=60, gt=0)
    lookback_secs: int = Field(default=3600, gt=0)
    min_samples: int = Field(default=30, ge=2)
    # Multiplier on realized vol to get the forecast used for fair value. 1.0 = no view.
    forecast_scale: float = Field(default=1.0, gt=0)


class FeesConfig(_Strict):
    # Largest fraction of an option's premium the venue fee may take. The flat per-contract
    # fee is read from the instrument.
    option_premium_cap_rate: float = Field(gt=0, le=1)


class BacktestConfig(_Strict):
    starting_balances: list[str]


class LiveConfig(_Strict):
    testnet: bool = True
    api_key_env: str
    api_secret_env: str


class RecorderConfig(_Strict):
    # Venue ticker interval for greeks; None leaves the adapter default.
    greeks_interval: str | None = None
    # Seconds after the recorded series expires before the recorder exits for a restart.
    exit_delay_secs: float = Field(default=60.0, ge=0)


class AppConfig(_Strict):
    trader_id: str = "ZERODTE-001"
    # "<name>-<tag>", the form the engine requires of a strategy id.
    strategy_id: str = Field(default="ZeroDte-001", pattern=r"^[^-].*-[^-]+$")
    # One of the three live opt-ins. Never true in a committed profile.
    allow_live: bool = False
    # True marks a profile whose gates were relaxed to make a fixture trade. Runs from it are
    # plumbing checks and are never evidence (hard rule 4).
    plumbing: bool = False
    market: MarketConfig
    structure: StructureConfig
    gates: GatesConfig
    risk: RiskConfig
    exits: ExitConfig
    vol: VolConfig = Field(default_factory=VolConfig)
    fees: FeesConfig
    backtest: BacktestConfig
    live: LiveConfig
    recorder: RecorderConfig = Field(default_factory=RecorderConfig)

    @model_validator(mode="after")
    def _relaxed_edge_gate_is_declared(self) -> AppConfig:
        # Hard rule 4: a profile that pays to trade must say it is plumbing, so the run it
        # produces cannot be cited as evidence.
        if self.gates.min_edge_after_cost_bps < 0 and not self.plumbing:
            msg = "min_edge_after_cost_bps < 0 disables the edge gate: set plumbing: true"
            raise ValueError(msg)
        return self


def load_config(path: Path | str) -> AppConfig:
    with Path(path).open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        msg = f"{path} is not a YAML mapping"
        raise ValueError(msg)
    return AppConfig.model_validate(data)


def runs_dir() -> Path:
    """Where run artifacts go. Tests point this at a tmp dir so they never touch real runs."""
    return Path(os.environ.get(RUNS_DIR_ENV_VAR) or "runs")


def strategy_kwargs(
    config: AppConfig, *, journal_path: Path | str, dry_run: bool
) -> dict[str, Any]:
    """The flat keyword set `ZeroDteStrategyConfig` takes. The one place the two schemas meet.

    `dry_run` means exactly one thing: evaluate and journal, never submit an order.
    """
    # The engine builds the id as "<strategy_id>-<order_id_tag>", so hand it the two parts.
    name, _, tag = config.strategy_id.rpartition("-")
    return {
        "strategy_id": name,
        "order_id_tag": tag,
        "journal_path": str(journal_path),
        "dry_run": dry_run,
        "venue": config.market.venue,
        "underlying_id": config.market.underlying_id,
        "option_underlying": config.market.option_underlying,
        "option_settlement": config.market.option_settlement,
        "strike_width": config.structure.strike_width,
        "order_qty": config.structure.order_qty,
        "chain_snapshot_interval_ms": config.structure.chain_snapshot_interval_ms,
        "min_edge_after_cost_bps": config.gates.min_edge_after_cost_bps,
        "max_leg_spread_pct": config.gates.max_leg_spread_pct,
        "min_hours_to_expiry": config.gates.min_hours_to_expiry,
        "max_hours_to_expiry": config.gates.max_hours_to_expiry,
        "max_quote_age_secs": config.gates.max_quote_age_secs,
        "max_leg_quote_age_secs": config.gates.max_leg_quote_age_secs,
        "max_greeks_age_secs": config.gates.max_greeks_age_secs,
        "max_net_delta": config.risk.max_net_delta,
        "max_net_gamma": config.risk.max_net_gamma,
        "max_net_vega": config.risk.max_net_vega,
        "max_premium_at_risk": config.risk.max_premium_at_risk,
        "max_daily_loss": config.risk.max_daily_loss,
        "max_entries_per_session": config.risk.max_entries_per_session,
        "take_profit_pct": config.exits.take_profit_pct,
        "stop_loss_pct": config.exits.stop_loss_pct,
        "flatten_minutes_before_expiry": config.exits.flatten_minutes_before_expiry,
        "vol_sample_secs": config.vol.sample_secs,
        "vol_lookback_secs": config.vol.lookback_secs,
        "vol_min_samples": config.vol.min_samples,
        "vol_forecast_scale": config.vol.forecast_scale,
        "fee_premium_cap_rate": config.fees.option_premium_cap_rate,
    }
