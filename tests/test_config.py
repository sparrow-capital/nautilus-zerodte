"""The profile schema: a typo is an error, limits are positive, nothing committed is live."""

from __future__ import annotations

import copy
import importlib
import math
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy
from pydantic import ValidationError

from nautilus_zerodte import config as cfg
from nautilus_zerodte.config import AppConfig

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
ALL_PROFILES = pytest.mark.parametrize("name", sorted(p.name for p in CONFIGS.glob("*.yaml")))
RAW = yaml.safe_load((CONFIGS / "btc.yaml").read_text(encoding="utf-8"))
SECTIONS = sorted(name for name, value in RAW.items() if isinstance(value, dict))

# The only keys a profile may leave out. No limit but the entry cap is among them: a limit that
# falls back to a default is a limit nobody chose.
OPTIONAL = {
    ("structure", "chain_snapshot_interval_ms"),
    ("risk", "max_entries_per_session"),
    ("live", "testnet"),
    *((section, key) for section in ("vol", "recorder") for key in RAW[section]),
}
REQUIRED = [(s, key) for s in SECTIONS for key in RAW[s] if (s, key) not in OPTIONAL]
# Sections whose every key is a knob of the strategy, and the knobs the profile states.
STRATEGY_SECTIONS = ("market", "structure", "gates", "risk", "exits", "vol", "fees")
KNOBS = [(section, key) for section in STRATEGY_SECTIONS for key in sorted(RAW[section])]
NUMERIC = [(section, key) for section, key in KNOBS if not isinstance(RAW[section][key], str)]
# Every number must be positive but these two, which have their own cases below.
SIGNED = {("gates", "min_edge_after_cost_bps"), ("gates", "min_hours_to_expiry")}
MUST_BE_POSITIVE = [knob for knob in NUMERIC if knob not in SIGNED]
MAX_HOURS = RAW["gates"]["max_hours_to_expiry"]


def with_value(section: str | None, key: str, value: Any) -> dict[str, Any]:
    """The committed profile with one key replaced; `section=None` is the top level."""
    data = copy.deepcopy(RAW)
    (data if section is None else data[section])[key] = value
    return data


def without(section: str, key: str) -> dict[str, Any]:
    data = copy.deepcopy(RAW)
    del data[section][key]
    return data


def error_types(data: dict[str, Any]) -> set[str]:
    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate(data)
    return {error["type"] for error in excinfo.value.errors()}


# --- the committed profiles ---


def test_committed_profile_loads_and_states_what_the_checks_edit(app_config: AppConfig) -> None:
    assert app_config.plumbing is False
    assert app_config == cfg.load_config(str(CONFIGS / "btc.yaml")), "a str path loads the same"
    # Guard the guard: the per-key checks are vacuous over an empty list.
    sizes = [len(keys) for keys in (SECTIONS, KNOBS, MUST_BE_POSITIVE, REQUIRED)]
    assert all(size >= floor for size, floor in zip(sizes, (10, 28, 22, 25))), sizes
    assert all(AppConfig.model_validate(without(*key)) for key in OPTIONAL)


@ALL_PROFILES
def test_no_committed_profile_allows_live(name: str) -> None:
    assert cfg.load_config(CONFIGS / name).allow_live is False


@ALL_PROFILES
def test_no_committed_profile_points_at_mainnet(name: str) -> None:
    assert cfg.load_config(CONFIGS / name).live.testnet is True


def test_a_profile_that_says_nothing_about_live_is_not_live_and_cannot_be_switched() -> None:
    data = without("live", "testnet")
    del data["allow_live"]
    config = AppConfig.model_validate(data)
    assert (config.allow_live, config.live.testnet, config.plumbing) == (False, True, False)
    with pytest.raises(ValidationError):
        config.allow_live = True  # type: ignore[misc]
    with pytest.raises(ValidationError):
        config.risk.max_daily_loss = 1_000.0  # type: ignore[misc]


def test_negative_edge_gate_requires_plumbing_true() -> None:
    # Hard rule 4: a profile that pays to trade must say so, and its runs are never evidence.
    relaxed = with_value("gates", "min_edge_after_cost_bps", -0.01)
    assert error_types(relaxed) == {"value_error"}
    assert AppConfig.model_validate({**relaxed, "plumbing": True}).plumbing is True
    assert AppConfig.model_validate(with_value("gates", "min_edge_after_cost_bps", 0.0))


# --- unknown and missing keys ---


@pytest.mark.parametrize("section", [None, *SECTIONS])
def test_unknown_nested_key_is_an_error(section: str | None) -> None:
    # A typo in a limit must not fall back to a default. None is the top level.
    assert error_types(with_value(section, "not_a_real_key", 1)) == {"extra_forbidden"}


@pytest.mark.parametrize(("section", "key"), REQUIRED)
def test_a_required_key_has_no_default(section: str, key: str) -> None:
    assert error_types(without(section, key)) == {"missing"}


@pytest.mark.parametrize("content", ["", "- a\n- b\n", "just a string\n", "42\n"])
def test_a_profile_that_is_not_a_mapping_is_an_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="not a YAML mapping"):
        cfg.load_config(path)


# --- field validators ---


@pytest.mark.parametrize(("section", "key"), MUST_BE_POSITIVE)
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_limit_is_rejected(section: str, key: str, value: int) -> None:
    assert error_types(with_value(section, key, value)) <= {"greater_than", "greater_than_equal"}


@pytest.mark.parametrize(("section", "key"), NUMERIC)
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_nan_or_infinite_limit_is_rejected(section: str, key: str, value: float) -> None:
    # NaN never trips, and `.inf` is a disabled guardrail that looks like a limit.
    assert error_types(with_value(section, key, value)) == {"finite_number"}


@pytest.mark.parametrize(
    ("section", "key", "ok", "bad", "error"),
    [
        ("gates", "min_hours_to_expiry", 0, -0.5, "greater_than_equal"),
        ("gates", "min_hours_to_expiry", MAX_HOURS, MAX_HOURS + 0.01, "value_error"),
        ("exits", "stop_loss_pct", 1.0, 1.01, "less_than_equal"),
        ("fees", "option_premium_cap_rate", 1.0, 1.01, "less_than_equal"),
        ("vol", "min_samples", 2, 1, "greater_than_equal"),
        ("risk", "max_entries_per_session", 1, 1.5, "int_from_float"),
        # "<name>-<tag>", the form the engine requires of a strategy id.
        (None, "strategy_id", "Zero-Dte-001", "ZeroDte", "string_pattern_mismatch"),
        (None, "strategy_id", "a-b", "ZeroDte-", "string_pattern_mismatch"),
        (None, "strategy_id", "a-b", "-001", "string_pattern_mismatch"),
    ],
)
def test_a_key_with_its_own_rule_trips_at_its_boundary(section, key, ok, bad, error) -> None:
    assert AppConfig.model_validate(with_value(section, key, ok))
    assert error_types(with_value(section, key, bad)) == {error}


# --- environment ---


def test_environment_isolation_and_the_runs_dir_fallback(monkeypatch, tmp_path: Path) -> None:
    # Named in the operator docs and exported in shells; a rename silently disables them.
    assert (cfg.LIVE_ENV_VAR, cfg.RUNS_DIR_ENV_VAR) == ("ZERODTE_ALLOW_LIVE", "ZERODTE_RUNS_DIR")
    assert cfg.LIVE_ENV_VAR not in os.environ
    assert cfg.runs_dir() == tmp_path / "runs", "runs_dir() honours the variable conftest sets"
    monkeypatch.setenv(cfg.RUNS_DIR_ENV_VAR, "")
    assert cfg.runs_dir() == Path("runs"), "empty falls back to runs/"
    monkeypatch.delenv(cfg.RUNS_DIR_ENV_VAR)
    assert cfg.runs_dir() == Path("runs"), "and so does unset"


# --- the flat keyword set handed to the strategy ---


def kwargs_of(data: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    arguments = {"journal_path": "j.jsonl", "dry_run": True, **overrides}
    return cfg.strategy_kwargs(AppConfig.model_validate(data), **arguments)


def test_strategy_kwargs_carry_the_callers_arguments_and_a_two_part_id(tmp_path: Path) -> None:
    for dry_run in (True, False):
        kwargs = kwargs_of(RAW, journal_path=tmp_path / "j.jsonl", dry_run=dry_run)
        assert kwargs["dry_run"] is dry_run
        assert kwargs["journal_path"] == str(tmp_path / "j.jsonl")
    # The engine joins name and tag with a dash; the whole id would get a second tag appended.
    kwargs = kwargs_of(with_value(None, "strategy_id", "Zero-Dte-001"))
    assert (kwargs["strategy_id"], kwargs["order_id_tag"]) == ("Zero-Dte", "001")


def _changed(value: Any) -> Any:
    """A different value of the same kind that every field validator still accepts."""
    if isinstance(value, str):
        return value + "X"
    return value + 1 if isinstance(value, int) else value * 0.5 + 0.001


@pytest.mark.parametrize(("section", "key"), KNOBS)
def test_every_strategy_knob_in_the_profile_reaches_the_strategy(section: str, key: str) -> None:
    # A limit that is validated and then handed to nothing is not a limit.
    baseline = kwargs_of(RAW)
    new_value = _changed(RAW[section][key])
    changed = kwargs_of(with_value(section, key, new_value))
    differing = {name for name in baseline if baseline[name] != changed[name]}
    assert len(differing) == 1, f"{section}.{key} changed {sorted(differing)}"
    assert changed[differing.pop()] == new_value


def test_strategy_kwargs_are_exactly_the_fields_of_the_config_class_the_path_names() -> None:
    def resolve(path: str) -> Any:
        module, _, name = path.partition(":")
        return getattr(importlib.import_module(module), name)

    config_class = resolve(cfg.STRATEGY_CONFIG_PATH)
    base = set(StrategyConfig.__struct_fields__)
    kwargs = kwargs_of(RAW)
    assert set(kwargs) - base == set(config_class.__struct_fields__) - base
    config_class(**kwargs)
    assert issubclass(resolve(cfg.STRATEGY_PATH), Strategy)
