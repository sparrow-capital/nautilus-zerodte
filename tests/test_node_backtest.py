"""run_backtest end to end: a scripted strategy over a four-quote catalog, then the real one."""

from __future__ import annotations

import hashlib
import json
import platform
import re
import shutil
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import nautilus_trader
import pytest
from nautilus_trader.config import ImportableStrategyConfig, StrategyConfig
from nautilus_trader.core.datetime import dt_to_unix_nanos
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import CryptoOption
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

from nautilus_zerodte import node
from nautilus_zerodte.config import STRATEGY_PATH, runs_dir
from nautilus_zerodte.node import catalog_sha256, format_summary, run_backtest
from nautilus_zerodte.synthetic import build_synthetic_catalog, synthetic_option, synthetic_perp
from nautilus_zerodte.venues import deribit

CALL = "BTC-19MAY26-72000-C.DERIBIT"
T0 = dt_to_unix_nanos("2026-05-19T07:00:00Z")
GIT_SHA = "0123456789abcdef0123456789abcdef01234567"
# The call's (bid, ask), one quote a second from T0, with 5.0 displayed on each side.
QUOTES = [("0.0099", "0.0100"), ("0.0120", "0.0121"), ("0.0120", "0.0121"), ("0.0110", "0.0111")]
# A step is (quote number, side, quantity) and, to rest an order instead, a limit price.
ROUND_TRIP = [(0, "BUY", "1.0"), (1, "SELL", "1.0")]


class ScriptedConfig(StrategyConfig, frozen=True):
    steps: list[list[int | str]]


class Scripted(Strategy):
    """Sends each step on that quote of the call: IOC at the far touch, or GTC at a price."""

    def on_start(self) -> None:
        self._quote_number = 0
        self.subscribe_quote_ticks(InstrumentId.from_str(CALL))

    def on_quote_tick(self, tick: QuoteTick) -> None:
        for number, side, qty, *price in self.config.steps:
            if number == self._quote_number:
                touch = tick.ask_price if side == "BUY" else tick.bid_price
                order = self.order_factory.limit(
                    instrument_id=tick.instrument_id,
                    order_side=OrderSide[side],
                    quantity=Quantity.from_str(qty),
                    price=Price.from_str(price[0]) if price else touch,
                    time_in_force=TimeInForce.GTC if price else TimeInForce.IOC,
                )
                self.submit_order(order)
        self._quote_number += 1


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The adapter's perpetual and one call, quoted as QUOTES says. No synthetic marker."""

    def quote(instrument, bid: str, ask: str, size: int, number: int) -> QuoteTick:
        prices, sizes = map(Price.from_str, (bid, ask)), [instrument.make_qty(size)] * 2
        return QuoteTick(instrument.id, *prices, *sizes, *[T0 + number * 10**9] * 2)

    perp = synthetic_perp()
    call = synthetic_option(72_000, is_call=True, expiry_ns=T0 + 3600 * 10**9, activation_ns=0)
    quotes = [quote(call, bid, ask, 5, number) for number, (bid, ask) in enumerate(QUOTES)]
    quotes.append(quote(perp, "72000.0", "72000.5", 50_000, 0))
    path = tmp_path_factory.mktemp("recorded")
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([perp, call])
    catalog.write_data(quotes)
    return path


@pytest.fixture
def run(app_config, recorded, tmp_path):
    def run_scripted(steps, name="run", *, config=app_config, catalog=recorded):
        scripted = ImportableStrategyConfig(
            strategy_path=f"{__name__}:Scripted",
            config_path=f"{__name__}:ScriptedConfig",
            config={"steps": steps},
        )
        return run_backtest(config, catalog, run_dir=tmp_path / name, strategies=[scripted])

    return run_scripted


@pytest.fixture
def clean_git(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tree under test is usually dirty; pin the git state where a test asserts on it.
    monkeypatch.setattr(node, "_git_state", lambda: (GIT_SHA, False))


def _read(run_dir: Path, name: str) -> dict:
    return json.loads((run_dir / name).read_text(encoding="utf-8"))


def test_guardrail_round_trip_pnl_is_premium_difference_times_quantity_less_fees(run):
    # Without linearize_option the engine books qty * (1/open - 1/close): 8.33 BTC, not 0.001.
    summary = run([(0, "BUY", "0.5"), (1, "SELL", "0.5")])

    # By hand: bought at 0.0100, sold at 0.0120, the flat 0.0003 per contract on each fill.
    assert (summary.n_fills, summary.n_closed_positions, summary.n_open_positions) == (2, 1, 0)
    assert summary.realized_pnl_gross == {"BTC": Decimal("0.0010")}
    assert summary.commissions == {"BTC": Decimal("0.0003")}
    # Flat at the end, so the account moved by exactly the realized PnL.
    assert summary.realized_pnl_net == summary.balance_change == {"BTC": Decimal("0.0007")}
    assert summary.win_rate == 1.0


def test_same_inputs_give_the_same_numbers(run):
    first, second = (run(ROUND_TRIP, name).to_json_dict() for name in ("first", "second"))

    # T2 at the runner: nothing but the run directory differs.
    assert first.pop("run_dir") != second.pop("run_dir")
    assert first == second
    assert first["n_fills"] == 2


def test_reopened_position_counts_each_closed_cycle(run):
    # NETTING keeps one position per instrument; the first cycle is only in the snapshots.
    summary = run([*ROUND_TRIP, (2, "BUY", "1.0"), (3, "SELL", "1.0")])

    # By hand: 0.0100 -> 0.0120 is +0.0020, 0.0121 -> 0.0110 is -0.0011, four fills at 0.0003.
    assert (summary.n_fills, summary.n_closed_positions, summary.n_open_positions) == (4, 2, 0)
    assert summary.win_rate == 0.5
    assert summary.realized_pnl_gross == {"BTC": Decimal("0.0009")}
    assert summary.commissions == {"BTC": Decimal("0.0012")}
    assert summary.realized_pnl_net == summary.balance_change == {"BTC": Decimal("-0.0003")}


def test_guardrail_resting_limit_never_fills_as_maker(run):
    # T9: a bid rests at 0.0120 from quote 1 and the ask comes down through it to 0.0111 at
    # quote 3. The engine's own FillModel fills it there, even with prob_fill_on_limit=0.
    summary = run([(1, "BUY", "1.0", "0.0120")])

    assert (summary.n_fills, summary.n_open_positions) == (0, 0)


def test_guardrail_ioc_fills_cannot_take_more_than_the_displayed_size(run):
    # T9: two orders for 4 against 5 displayed fill 4 and 1, not 4 and 4.
    summary = run([(0, "BUY", "4.0"), (0, "BUY", "4.0")])

    assert summary.n_fills == 2
    # The summary carries no quantities; the flat 0.0003 per contract shows 5 were filled.
    assert summary.commissions == {"BTC": Decimal("0.0015")}


def test_run_writes_summary_and_manifest(run, recorded, app_config, tmp_path, clean_git):
    summary = run(ROUND_TRIP)

    assert summary.run_dir == tmp_path / "run"
    assert _read(summary.run_dir, "summary.json") == summary.to_json_dict()
    # Amounts are strings so they survive JSON exactly.
    assert summary.to_json_dict()["realized_pnl_net"] == {"BTC": "0.0014"}
    manifest = _read(summary.run_dir, "manifest.json")
    config_dump = app_config.model_dump(mode="json")
    config_hash = hashlib.sha256(json.dumps(config_dump, sort_keys=True).encode()).hexdigest()
    assert manifest.pop("started_at").endswith("+00:00")
    # What actually ran, since `strategies` replaced the profile's strategy.
    assert manifest.pop("strategies")[0]["strategy_path"] == f"{__name__}:Scripted"
    assert manifest == {
        "config": config_dump,
        "config_sha256": config_hash,
        "git_sha": GIT_SHA,
        "git_dirty": False,
        "catalog_path": str(recorded.resolve()),
        "catalog_sha256": catalog_sha256(recorded),
        "data_start": "2026-05-19T07:00:00.000000000Z",
        "data_end": "2026-05-19T07:00:03.000000000Z",
        "fill_model_seed": deribit.FILL_MODEL_SEED,
        "nautilus_trader_version": nautilus_trader.__version__,
        "python_version": platform.python_version(),
    }


def test_every_backtest_appends_one_line_to_the_trial_registry(run):
    # T10: a run cannot finish without being counted, and a later run rewrites nothing.
    registry = runs_dir() / "trials.jsonl"
    first = run([], "first")
    after_first = registry.read_text(encoding="utf-8")
    run(ROUND_TRIP[:1], "second")

    text = registry.read_text(encoding="utf-8")
    assert text.startswith(after_first)
    trials = [json.loads(line) for line in text.splitlines()]
    manifest, summary = _read(first.run_dir, "manifest.json"), _read(first.run_dir, "summary.json")
    del summary["run_dir"]
    identity = {key: manifest[key] for key in ("started_at", "config_sha256", "catalog_sha256")}
    assert trials[0] == {"run": "first", **identity, **summary}
    # Nothing traded: zero in the account's currency, not an empty mapping.
    assert (summary["win_rate"], summary["commissions"]) == (None, {"BTC": "0"})
    assert summary["realized_pnl_net"] == summary["balance_change"] == {"BTC": "0"}
    assert [(trial["run"], trial["n_fills"]) for trial in trials[1:]] == [("second", 1)]


@pytest.mark.parametrize(
    ("steps", "git_state", "plumbing", "reasons"),
    [
        (ROUND_TRIP, (GIT_SHA, False), False, ()),
        (ROUND_TRIP, (GIT_SHA, True), False, ("git tree is dirty",)),
        (ROUND_TRIP, (None, None), False, ("no git commit SHA",)),
        (ROUND_TRIP, (GIT_SHA, False), True, ("profile is marked plumbing",)),
        (ROUND_TRIP[:1], (GIT_SHA, False), False, ("1 position(s) still open at the end",)),
        (ROUND_TRIP, (GIT_SHA, True), True, ("profile is marked plumbing", "git tree is dirty")),
    ],
)
def test_evidence_needs_a_clean_committed_tree_a_flat_book_and_a_profile_not_marked_plumbing(
    run, app_config, monkeypatch, steps, git_state, plumbing, reasons
):
    monkeypatch.setattr(node, "_git_state", lambda: git_state)

    summary = run(steps, config=app_config.model_copy(update={"plumbing": plumbing}))

    assert summary.not_evidence_reasons == reasons
    assert summary.evidence is (not reasons)


def test_git_state_is_that_of_the_working_directory_not_of_the_package(tmp_path, monkeypatch):
    monkeypatch.chdir(Path(__file__).parent)
    sha, dirty = node._git_state()
    # A source checkout has both; an exported tree has neither.
    assert sha is None or (re.fullmatch(r"[0-9a-f]{40}", sha) and isinstance(dirty, bool))
    # Unknown outside any repository, wherever the package itself sits.
    monkeypatch.chdir(tmp_path)
    assert node._git_state() == (None, None)
    # And unknown without git.
    monkeypatch.chdir(Path(__file__).parent)
    monkeypatch.setenv("PATH", "")
    assert node._git_state() == (None, None)


@pytest.mark.parametrize(
    ("market", "match"),
    [
        ({"venue": "ELSEWHERE"}, "no backtest venue for 'ELSEWHERE'"),
        ({"option_underlying": "ETH"}, "has no DERIBIT options on ETH settled in BTC"),
        ({"underlying_id": "ETH-PERPETUAL.DERIBIT"}, "has no quotes for ETH-PERPETUAL.DERIBIT"),
    ],
)
def test_a_market_the_catalog_cannot_serve_is_refused(run, app_config, market, match):
    config = app_config.model_copy(update={"market": app_config.market.model_copy(update=market)})

    with pytest.raises(ValueError, match=match):
        run([], config=config)


def test_missing_catalog_is_refused(run, tmp_path):
    with pytest.raises(FileNotFoundError, match="is not a directory"):
        run([], catalog=tmp_path / "nowhere")


def test_reused_run_dir_is_refused(run):
    run([])

    with pytest.raises(FileExistsError, match="holds exactly one run"):
        run([])


def test_only_options_matching_the_configured_market_are_loaded(recorded, app_config, tmp_path):
    catalog = ParquetDataCatalog(str(shutil.copytree(recorded, tmp_path / "catalog")))
    fields = CryptoOption.to_dict(catalog.instruments(instrument_ids=[CALL])[0])
    # Each differs from the call in one thing: underlying, settlement currency, venue.
    others = [
        {"id": "ETH-19MAY26-3000-C.DERIBIT", "underlying": "ETH"},
        {"id": "BTC_USDC-19MAY26-72000-C.DERIBIT", "settlement_currency": "USDC"},
        {"id": "BTC-19MAY26-72000-C.ELSEWHERE"},
    ]
    catalog.write_data([CryptoOption.from_dict({**fields, **other}) for other in others])

    assert len(catalog.instruments()) == 5
    assert node._option_ids(catalog, app_config.market) == [CALL]


def test_catalog_hash_covers_file_names_and_bytes(tmp_path):
    def digest(root: str, name: str, data: bytes) -> str:
        (tmp_path / root / "data").mkdir(parents=True)
        (tmp_path / root / "data" / name).write_bytes(data)
        return catalog_sha256(tmp_path / root)

    original = digest("catalog", "a.parquet", b"one")
    # Where the catalog sits does not matter; what is in it does.
    assert digest("copy", "a.parquet", b"one") == original
    assert digest("edited", "a.parquet", b"onE") != original
    assert digest("renamed", "b.parquet", b"one") != original


def test_format_summary_leads_with_whether_the_run_may_be_cited(run, clean_git):
    summary = run(ROUND_TRIP)

    # By hand: one contract bought at 0.0100 and sold at 0.0120, two fills at 0.0003.
    assert format_summary(summary).splitlines() == [
        "EVIDENCE",
        f"run dir:            {summary.run_dir}",
        "fills:              2",
        "positions:          1 closed, 0 open",
        "win rate:           100.0%",
        "realized PnL net:   0.0014 BTC",
        "realized PnL gross: 0.0020 BTC",
        "commissions:        0.0006 BTC",
        "balance change:     0.0014 BTC",
    ]
    reasons = ("catalog is synthetic", "git tree is dirty")
    refused = replace(summary, evidence=False, not_evidence_reasons=reasons, win_rate=None)
    lines = format_summary(refused).splitlines()
    assert lines[0] == "PLUMBING RUN - not evidence: catalog is synthetic; git tree is dirty"
    assert lines[4] == "win rate:           n/a"


def test_default_synthetic_market_makes_the_profile_strategy_trade_and_end_flat(
    app_config, tmp_path, clean_git
):
    # What the synthetic market is for: the whole pipeline runs, the order path included.
    summary = run_backtest(app_config, build_synthetic_catalog(tmp_path / "catalog"))

    assert summary.n_fills > 0
    assert summary.n_closed_positions > 0
    assert summary.n_open_positions == 0
    assert summary.balance_change == summary.realized_pnl_net
    # However good it looks, it is not evidence.
    assert (summary.evidence, summary.not_evidence_reasons) == (False, ("catalog is synthetic",))
    # With no `run_dir` it is a UTC-stamped directory under the runs dir. With no `strategies`
    # it is the profile's strategy, journalling there and submitting orders: dry_run is the
    # paper node's observe mode.
    assert summary.run_dir.parent == runs_dir()
    assert re.fullmatch(r"\d{8}T\d{6}Z-backtest", summary.run_dir.name)
    (strategy,) = _read(summary.run_dir, "manifest.json")["strategies"]
    assert strategy["strategy_path"] == STRATEGY_PATH
    assert strategy["config"]["journal_path"] == str(summary.run_dir / "journal.jsonl")
    assert strategy["config"]["dry_run"] is False
