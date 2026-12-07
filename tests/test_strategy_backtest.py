"""ZeroDteStrategy through the real backtest runner over synthetic markets.

Nothing replaces the engine. Where a backtest cannot produce a fault (a book that changes between
two orders at one timestamp, an order the venue or the risk engine refuses, a restart), `Faulty`
injects exactly that fault. The profile is never relaxed to make a trade happen; a test changes
it only to pick the exit or the cap under test. The market is the synthetic one at 0.65 implied
vol, where the unchanged profile enters once and stops out and, with three entries allowed, the
next two round trips are a win and a loss.
"""

from __future__ import annotations

import shutil
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.config import ImportableStrategyConfig
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId, StrategyId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

from nautilus_zerodte import config as profile
from nautilus_zerodte.gates import StrategyState
from nautilus_zerodte.journal import Journal, gate_report
from nautilus_zerodte.node import run_backtest
from nautilus_zerodte.strategy import ZeroDteStrategy
from nautilus_zerodte.synthetic import build_synthetic_catalog

PROFILE = Path(__file__).resolve().parents[1] / "configs" / "btc.yaml"
PERP = "BTC-PERPETUAL.DERIBIT"
LOWEST_CALL = "BTC-19MAY26-68000-C.DERIBIT"  # never a leg of the baseline's trades
ENTRY = ["long_entry", "short_entry"]
EXIT = ["short_exit", "long_exit"]
STOPPED_OUT = ["submit", "entry_fill", "stop_loss", "exit_fill"]
FLATTENED = ["submit", "entry_fill", "session_blackout", "exit_fill"]
HOLD = {"take_profit_pct": 100.0, "stop_loss_pct": 1.0}  # out of reach: the flatten alert closes
NS = 1_000_000_000

# Terms that turn an order into one the strategy would never build, for `Faulty` to send instead.
REJECTED_BY_VENUE = {"post_only": True, "time_in_force": TimeInForce.GTC}  # would take liquidity
DENIED_BY_RISK_ENGINE = {"price": Price.from_str("0.00361")}  # finer than the tick
MISSES_THE_ASK = {"price": Price.from_str("0.0001")}  # IOC accepted, canceled without a fill
OVERSIZED = {"quantity": Quantity.from_str("0.5")}  # more than a thin market displays


class Faulty(ZeroDteStrategy):
    """The strategy with a fault a backtest cannot produce. `run(fault=...)` sets it per run."""

    fault = {}

    def on_start(self):
        # "held": that call is bought a minute in, under "owner" or the strategy's own id.
        # "restart": on_start runs only after that, which is what a restarted process finds.
        now = self.clock.utc_now()
        if "held" in self.fault:
            self.clock.set_time_alert("hold", now + timedelta(minutes=1), self._hold)
        if "restart" in self.fault:
            late = now + timedelta(minutes=2)
            self.clock.set_time_alert("restart", late, lambda _: ZeroDteStrategy.on_start(self))
        else:
            super().on_start()

    def _hold(self, _event):
        held = InstrumentId.from_str(self.fault["held"])
        owner = StrategyId(self.fault.get("owner", str(self.id)))
        qty = self.cache.instrument(held).make_qty(self.config.order_qty)
        buy = (held, OrderSide.BUY, qty, self.cache.quote_tick(held).ask_price, TimeInForce.IOC)
        self.submit_order(OrderFactory(self.trader_id, owner, self.clock).limit(*buy))

    def _gather(self):
        if "gather" in self.fault:  # fact gathering raises it on every slice
            raise self.fault["gather"]
        return super()._gather()

    def _slice_data(self, instrument_id):
        # "short_gone": the short leg's bid is gone between the gate decision and the long's fill.
        data = super()._slice_data(instrument_id)
        pending = "short_gone" in self.fault and self._state is StrategyState.PENDING_ENTRY
        if pending and instrument_id == self._trip.short_id:
            quote, empty = data.quote, {"bid_price": 0.0, "bid_size": 0.0}
            ask = {name: getattr(quote, name) for name in ("ask_price", "ask_size", "ts_event")}
            return SimpleNamespace(quote=SimpleNamespace(**empty, **ask))
        return data

    def submit_order(self, order, *args, **kwargs):
        # A role name: that role's order goes out with these terms changed, under the same order
        # id, so the strategy sees the real engine's answer to an order it would never build.
        twin = self.fault.get(self._working[1]) if self._working else None
        if twin:
            same = ("instrument_id", "quantity", "price", "time_in_force", "client_order_id")
            terms = {"order_side": order.side} | {name: getattr(order, name) for name in same}
            order = self.order_factory.limit(**(terms | twin))
        super().submit_order(order, *args, **kwargs)


class Run:
    """A finished backtest: the engine's summary and what the strategy journalled."""

    def __init__(self, summary, entries):
        self.summary, self.entries = summary, entries
        self.gates = gate_report(entries)
        self.roles = [p["role"] for p in self.payloads("ORDER_SUBMIT")]
        self.reasons = [p["reason"] for p in self.payloads("FSM_TRANSITION")]
        self.fills = [(p["role"], p["qty"]) for p in self.payloads("FILL")]
        rejects = (e for e in entries if e.payload["event"] == "GATE_REJECT")
        self.rejections = [(e.stage.value, e.payload["breached_rules"]) for e in rejects]
        # The first entry: when, and its legs.
        intent = next((e for e in entries if e.payload["event"] == "GREEK_PASSED"), None)
        self.entered_ns = intent and intent.ts_ns
        self.long_id = intent and intent.payload["long"]["instrument_id"]
        self.short_id = intent and intent.payload["short"]["instrument_id"]

    def payloads(self, event):
        return [e.payload for e in self.entries if e.payload["event"] == event]

    def first(self, event):
        return next(e for e in self.entries if e.payload["event"] == event)


def run(catalog, root, *, fault=None, dry_run=False, **sections):
    """One backtest in `root / "run"` of the profile with some fields of some sections replaced."""
    config = profile.load_config(PROFILE)
    changed = {name: getattr(config, name).model_copy(update=new) for name, new in sections.items()}
    config = config.model_copy(update=changed)
    journal = root / "run" / "journal.jsonl"
    Faulty.fault = fault or {}
    strategy = ImportableStrategyConfig(
        strategy_path=f"{__name__}:Faulty" if fault else profile.STRATEGY_PATH,
        config_path=profile.STRATEGY_CONFIG_PATH,
        config=profile.strategy_kwargs(config, journal_path=journal, dry_run=dry_run),
    )
    summary = run_backtest(config, catalog, run_dir=journal.parent, strategies=[strategy])
    return Run(summary, Journal.load(journal))


def build(out, **market):
    return build_synthetic_catalog(out, **{"implied_vol": 0.65, **market})


def edited(source, target, which, change=None, cls=QuoteTick, after=0, before=2**63):
    """A copy of a catalog with `change(row)` in place of each row of the instruments `which`
    picks that falls between the two times. Without `change` those rows are dropped."""
    shutil.copytree(source, target)
    catalog = ParquetDataCatalog(str(target))
    folder = target / "data" / ("quote_tick" if cls is QuoteTick else "option_greeks")
    for instrument_dir in sorted(folder.iterdir()):
        if which(instrument_dir.name):
            rows = catalog.query(cls, identifiers=[instrument_dir.name])
            rows = [change and change(r) if after < r.ts_event < before else r for r in rows]
            shutil.rmtree(instrument_dir)
            catalog.write_data([r for r in rows if r is not None])
    return target


def requote(row, **sizes):
    """`row` with new displayed bid or ask sizes. 0 empties a side as the venue does: price 0."""
    fields = QuoteTick.to_dict(row)
    for side, new in sizes.items():
        price, size = getattr(row, f"{side}_price"), getattr(row, f"{side}_size")
        if float(size):  # a side that is already empty stays empty
            fields[f"{side}_size"] = str(Quantity(new, size.precision))
            fields[f"{side}_price"] = str(Price(float(price) if new else 0.0, price.precision))
    return QuoteTick.from_dict(fields)


NO_BID, NO_ASK = partial(requote, bid=0), partial(requote, ask=0)


def graft(target, source, *, options):
    """Add a later catalog's underlying quotes to an earlier one, and with `options` its options."""
    folders = ("crypto_option", "quote_tick", "option_greeks") if options else ("quote_tick",)
    for folder in folders:
        for instrument_dir in (source / "data" / folder).iterdir():
            if options or instrument_dir.name == PERP:
                copy = target / "data" / folder / instrument_dir.name
                shutil.copytree(instrument_dir, copy, dirs_exist_ok=True)


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    """Root for module-scoped catalogs and runs, which start before the per-test runs redirect."""
    root = tmp_path_factory.mktemp("shared")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(profile.RUNS_DIR_ENV_VAR, str(root / "runs"))
        yield root


@pytest.fixture(scope="module")
def market(shared):
    return build(shared / "market")


@pytest.fixture(scope="module")
def baseline(market, shared):
    """The unchanged profile: one round trip that stops out."""
    return run(market, shared / "baseline")


@pytest.fixture(scope="module")
def three_entries(market, shared):
    """Three entries allowed: a loss, a win, a loss."""
    return run(market, shared / "three_entries", risk={"max_entries_per_session": 3})


@pytest.fixture(scope="module")
def short_bid_gone(market, shared, baseline):
    """The baseline, but from the entry on each leg quotes only the side an exit takes: the short
    leg has an ask and no bid, the long leg a bid and no ask."""
    long, short, entered = baseline.long_id, baseline.short_id, baseline.entered_ns
    no_bid = edited(market, shared / "no_bid", lambda i: i == short, NO_BID, after=entered)
    catalog = edited(no_bid, shared / "exit_sides", lambda i: i == long, NO_ASK, after=entered)
    return run(catalog, shared / "short_bid_gone")


@pytest.fixture(scope="module")
def later(shared):
    """A second series on the same day: expiry 11:00, quoted from 08:00:10, on strikes offset by
    500 so that it shares no instrument id with the 08:00 series."""
    times = {"start": "2026-05-19T08:00:10Z", "end": "2026-05-19T10:45:00Z"}
    strikes = tuple(range(68_500, 76_501, 1_000))
    return build(
        shared / "later", **times, expiry="2026-05-19T11:00:00Z", spot=72_400.0, strikes=strikes
    )


@pytest.fixture(scope="module")
def two_sessions(shared, later):
    catalog = build(shared / "two_sessions", end="2026-05-19T08:00:00Z")
    graft(catalog, later, options=True)
    return catalog


@pytest.fixture(scope="module")
def stranded(two_sessions, shared, baseline):
    """Two sessions; the first entry's short leg has no ask from the entry on, so cannot close."""
    short, entered = baseline.short_id, baseline.entered_ns
    catalog = edited(two_sessions, shared / "no_ask", lambda i: i == short, NO_ASK, after=entered)
    return run(catalog, shared / "stranded")


# -- entry and exit -------------------------------------------------------------------------


def test_enters_with_two_leg_orders_long_first_and_ends_flat(baseline):
    intent = baseline.first("GREEK_PASSED").payload
    long, short = intent["long"], intent["short"]
    orders = baseline.payloads("ORDER_SUBMIT")[:2]
    # Each leg crosses its own spread.
    assert [(o["role"], o["side"], o["instrument_id"], o["price"]) for o in orders] == [
        ("long_entry", "BUY", long["instrument_id"], long["ask"]),
        ("short_entry", "SELL", short["instrument_id"], short["bid"]),
    ]
    assert short["strike"] == long["strike"] + 1_000.0
    # The short is sent only after the long has filled, and one intent id ties the trip together.
    trip = [e.payload["event"] for e in baseline.entries if e.ref_id == "ZeroDte-001-1"]
    assert trip[:6] == ["GREEK_PASSED", "FSM_TRANSITION", "ORDER_SUBMIT", "FILL"] + trip[2:4]
    assert {e.ref_id for e in baseline.entries} == {None, "ZeroDte-001-1"}
    # The profile's id, through the JSON round trip the engine gives a strategy config.
    assert {e.strategy_id for e in baseline.entries} == {"ZeroDte-001"}
    stop = baseline.first("STRATEGY_STOP").payload
    assert (stop["state"], stop["open_positions"]) == (StrategyState.FLAT.value, 0)
    assert (baseline.summary.n_fills, baseline.summary.n_open_positions) == (4, 0)


def test_exit_buys_back_the_short_leg_before_selling_the_long(baseline):
    orders = baseline.payloads("ORDER_SUBMIT")
    assert [(o["role"], o["side"]) for o in orders[2:]] == list(zip(EXIT, ["BUY", "SELL"]))
    # An exit may only reduce; an entry may not be reduce-only.
    assert [o["reduce_only"] for o in orders] == [False, False, True, True]


def test_stop_loss_exits_the_position(baseline):
    pnl = baseline.first("PNL").payload
    assert (baseline.reasons, pnl["exit_reason"]) == (STOPPED_OUT, "stop_loss")
    # Out on the first slice past the 50% cap, not with whatever is left at the flatten alert.
    assert -10_000 < pnl["edge_realized_bps"] <= -5_000


def test_take_profit_exits_the_position(three_entries):
    assert three_entries.reasons[4:8] == ["submit", "entry_fill", "take_profit", "exit_fill"]
    assert three_entries.payloads("PNL")[1]["realized_pnl"] > 0.0


@pytest.mark.parametrize(
    ("case", "minutes", "at", "blocked"),
    [("fresh", 120, "06:00:00", 0), ("old", 118, "06:02:00", 0), ("no_ask", 120, "06:02:00", 1)],
    ids=["fresh-quotes", "quotes-two-minutes-old", "blocked-until-the-short-has-an-ask-again"],
)
def test_forced_flatten_before_expiry_buys_back_the_short_leg_first(
    market, tmp_path, baseline, case, minutes, at, blocked
):
    catalog = market
    if case == "old":
        # Options requote every three minutes, so the alert lands two minutes after an update:
        # older than an entry accepts, but refusing to close on it would strand the position.
        catalog = build(tmp_path / "catalog", option_step_secs=180)
    elif case == "no_ask":
        # The short leg has no ask for the three minutes around the alert at 06:00.
        alert, short = baseline.entries[0].ts_ns + 3600 * NS, baseline.short_id
        window = {"after": alert - 60 * NS, "before": alert + 120 * NS}
        catalog = edited(market, tmp_path / "catalog", lambda i: i == short, NO_ASK, **window)
    result = run(catalog, tmp_path, exits={**HOLD, "flatten_minutes_before_expiry": minutes})
    assert (result.reasons, result.roles) == (FLATTENED, ENTRY + EXIT)
    exits = [e for e in result.entries if e.payload.get("role") in EXIT]
    assert {e.ts.time().isoformat() for e in exits} == {at}
    # A blocked exit is journalled once, then tried again on every slice.
    assert len(result.payloads("EXIT_BLOCKED")) == blocked
    assert result.summary.n_open_positions == 0


def test_one_sided_short_leg_blocks_the_exit_and_the_long_is_never_sold_first(stranded):
    # Nothing to buy the short back from: the stop cannot be valued and the flatten cannot start.
    assert stranded.reasons[:3] == FLATTENED[:3]
    # Journalled once, not once per slice, and the covering long stays where it is.
    assert [p["instrument_id"] for p in stranded.payloads("EXIT_BLOCKED")] == [stranded.short_id]
    assert (stranded.roles, stranded.summary.n_open_positions) == (ENTRY, 2)


def test_exit_proceeds_when_the_short_leg_has_an_ask_but_no_bid(short_bid_gone):
    # Each leg is closed on the one side it still quotes: the short's ask, then the long's bid.
    assert (short_bid_gone.roles, short_bid_gone.payloads("EXIT_BLOCKED")) == (ENTRY + EXIT, [])
    assert short_bid_gone.summary.n_open_positions == 0


def test_stop_loss_still_fires_when_the_short_legs_bid_has_vanished(short_bid_gone, baseline):
    # The stop is valued on the long's bid and the short's ask: same slice, same loss.
    assert short_bid_gone.reasons == STOPPED_OUT
    assert short_bid_gone.first("PNL") == baseline.first("PNL")


def test_journal_pnl_reconciles_with_the_engine_accounts(three_entries):
    pnl, summary = three_entries.payloads("PNL"), three_entries.summary
    intents, fills = three_entries.payloads("GREEK_PASSED"), three_entries.payloads("FILL")
    assert [p["exit_reason"] for p in pnl] == ["stop_loss", "take_profit", "stop_loss"]
    engine = {"realized_pnl": summary.realized_pnl_net, "commissions": summary.commissions}
    for key, by_currency in engine.items():
        assert sum(p[key] for p in pnl) == pytest.approx(float(by_currency["BTC"]), abs=1e-12)
    for n, (intent, trip) in enumerate(zip(intents, pnl, strict=True)):
        long_fill, short_fill = fills[4 * n : 4 * n + 2]
        # T7: the entry fees the edge gate predicted are what the venue charged.
        charged = long_fill["commission"] + short_fill["commission"]
        assert charged == pytest.approx(intent["entry_fees"] * intent["qty"], abs=1e-15)
        assert trip["entry_debit"] == pytest.approx(long_fill["price"] - short_fill["price"])
        assert trip["edge_predicted_bps"] == intent["edge_after_cost_bps"]
        realized = trip["realized_pnl"] / (trip["entry_debit"] * trip["qty"]) * 1e4
        assert trip["edge_realized_bps"] == pytest.approx(realized)


def test_rejections_are_counted_exactly_but_journalled_only_when_the_reason_changes(baseline):
    report, rejections = baseline.gates, baseline.rejections
    exited, flatten = baseline.first("PNL").ts_ns, baseline.first("FLATTEN_SKIPPED").ts_ns
    # A slice a second for 2h45m: each is evaluated, or skipped while the position is open.
    assert report.evaluations == 165 * 60 - (exited - baseline.entered_ns) // NS
    assert (report.passed, report.rejected) == (1, report.evaluations - 1)
    assert report.by_rule["max_entries_per_session"] == (flatten - exited) // NS
    assert len(rejections) < 20
    assert all(a != b for a, b in zip(rejections, rejections[1:]))
    # No FLAT -> EVALUATING -> FLAT round trips in the journal.
    assert len(baseline.payloads("FSM_TRANSITION")) == 4


# -- fail closed ----------------------------------------------------------------------------

LEGS = pytest.mark.parametrize("odd", [True, False], ids=["long-leg", "short-leg"])


def assert_no_entry_for_want_of_a_leg(market, root, odd, change=None, **where):
    """`change` hits the calls on every other strike, so each 1000-wide vertical has exactly one
    such leg: the long leg of the baseline's trade when `odd`, its short leg otherwise."""

    def which(instrument_id):
        parts = instrument_id.split(".")[0].split("-")
        return len(parts) == 4 and parts[3] == "C" and (int(parts[2]) // 1000) % 2 == odd

    result = run(edited(market, root / "catalog", which, change, **where), root)
    rules = set(result.gates.by_rule)
    assert (result.roles, result.summary.n_fills, result.gates.passed) == ([], 0, 0)
    assert rules == {"session_blackout", "vol_forecast_unavailable", "leg_data_unavailable"}
    assert ("OPERATIONAL", ["leg_data_unavailable"]) in result.rejections


@LEGS
def test_fail_closed_missing_greeks_on_a_leg(market, tmp_path, odd):
    # Quotes, but never any greeks.
    assert_no_entry_for_want_of_a_leg(market, tmp_path, odd, cls=OptionGreeks)


@LEGS
def test_fail_closed_stale_leg_quote(market, tmp_path, odd, baseline):
    # Quoting stops five minutes in while the greeks keep ticking. The slice goes on serving the
    # last quote, so only its age says it is dead.
    cut = baseline.entries[0].ts_ns + 300 * NS
    assert_no_entry_for_want_of_a_leg(market, tmp_path, odd, after=cut)


@LEGS
def test_fail_closed_one_sided_leg_book(market, tmp_path, odd):
    assert_no_entry_for_want_of_a_leg(market, tmp_path, odd, NO_BID)


@pytest.mark.parametrize("rule", ["underlying_quote_stale", "chain_snapshot_stale"])
def test_fail_closed_one_feed_stops_while_the_other_carries_on(market, tmp_path, baseline, rule):
    # The underlying, or every option, stops a minute before the baseline's entry. The engine
    # keeps cutting chain snapshots on its timer, so a dead option feed shows only in the age of
    # the newest update inside one.
    is_perp = rule == "underlying_quote_stale"
    cut = {"which": lambda i: (i == PERP) == is_perp, "after": baseline.entered_ns - 60 * NS}
    quotes_cut = edited(market, tmp_path / "quotes_cut", **cut)
    catalog = edited(quotes_cut, tmp_path / "catalog", cls=OptionGreeks, **cut)
    result = run(catalog, tmp_path)
    assert (result.roles, result.gates.passed) == ([], 0)
    # Nothing else was wrong yet: the stale feed is the whole rejection.
    assert ("OPERATIONAL", [rule]) in result.rejections
    assert result.gates.by_rule[rule] > 1_000


def test_fail_closed_no_vol_forecast(market, tmp_path):
    # More samples than the lookback can ever hold: the forecast never exists.
    report = run(market, tmp_path, vol={"min_samples": 61}).gates
    assert (report.passed, set(report.by_stage)) == (0, {"SESSION", "OPERATIONAL"})
    assert report.by_rule["vol_forecast_unavailable"] == report.by_stage["OPERATIONAL"]


def test_fail_closed_unknown_greeks_on_an_open_position(market, tmp_path, baseline):
    held = {"held": LOWEST_CALL}
    blind = edited(market, tmp_path / "blind", lambda i: i == LOWEST_CALL, cls=OptionGreeks)
    known = run(market, tmp_path / "known", fault=held)
    unknown = run(blind, tmp_path / "unknown", fault=held)
    # With greeks for the held leg the projected position is inside the caps and trades. The
    # round trip then closes its own two legs and leaves the held one alone.
    assert (known.roles, known.summary.n_open_positions) == (ENTRY + EXIT, 1)
    assert known.first("PNL").payload == baseline.first("PNL").payload
    # Without them the net greeks are unknown, and unknown is a rejection.
    assert (unknown.roles, unknown.summary.n_fills, unknown.gates.passed) == ([], 1, 0)
    assert ("GREEK", ["greeks_unknown"]) in unknown.rejections


def test_fail_closed_exception_in_evaluation_is_a_rejection_not_a_crash(market, tmp_path):
    result = run(market, tmp_path, fault={"gather": RuntimeError("boom")})
    rejection = result.first("GATE_REJECT")
    assert result.roles == []
    assert (rejection.stage.value, rejection.payload["error"]) == ("OPERATIONAL", "boom")
    assert rejection.payload["breached_rules"] == ["evaluation_exception:RuntimeError"]
    # The run went on to its end, rejecting every slice until the flatten alert closed entries.
    assert result.gates.by_rule["evaluation_exception:RuntimeError"] == 150 * 60
    assert result.first("STRATEGY_STOP").payload["state"] == StrategyState.FLAT.value


@pytest.mark.parametrize("owner", [{}, {"owner": "EXTERNAL"}], ids=["own-id", "external"])
def test_open_positions_at_start_are_journalled_and_nothing_is_opened(market, tmp_path, owner):
    # A restart cannot adopt a leg it finds open. Live reconciliation files such a leg under
    # EXTERNAL, not under the strategy's id, and it must stand the strategy down all the same.
    result = run(market, tmp_path, fault={"held": LOWEST_CALL, "restart": True, **owner})
    found = result.first("OPEN_POSITIONS_AT_START")
    assert (found.level, found.payload["instrument_ids"]) == ("ERROR", [LOWEST_CALL])
    assert (result.roles, result.summary.n_fills, result.gates.passed) == ([], 1, 0)
    assert result.rejections == [("SESSION", ["unmanaged_positions"])]
    assert result.gates.by_rule == {"unmanaged_positions": result.gates.evaluations}


def test_no_entries_after_the_flatten_alert_even_when_the_session_gate_would_allow_them(
    market, tmp_path, baseline
):
    # The SESSION gate is told the last hour is fine and the flatten alert is moved ahead of the
    # baseline's entry. Only the strategy's own flag is left to refuse that entry.
    gates, exits = {"min_hours_to_expiry": 0.0}, {"flatten_minutes_before_expiry": 148}
    result = run(market, tmp_path, gates=gates, exits=exits)
    assert result.first("FLATTEN_SKIPPED").ts_ns < baseline.entered_ns
    assert (result.roles, result.gates.passed) == ([], 0)
    # Every slice from the alert to the end of the data, 133 minutes of them, was refused.
    assert result.gates.by_rule["session_blackout"] == 133 * 60


# -- edge and caps --------------------------------------------------------------------------


def test_realized_vol_below_implied_never_trades_and_is_rejected_on_edge(tmp_path):
    result = run(build(tmp_path / "catalog", realized_vol=0.3), tmp_path)
    report = result.gates
    assert (result.roles, result.summary.n_fills, report.passed) == ([], 0, 0)
    assert report.by_rule["min_edge_after_cost_bps"] == report.by_stage["EDGE"] > 1_000
    assert "GREEK" not in report.by_stage


def test_vol_forecast_scale_multiplies_the_realized_vol_forecast(market, tmp_path, baseline):
    def first_forecast(result):
        rejects = (e for e in result.entries if e.payload.get("inputs", {}).get("vol_forecast"))
        return next((e.ts_ns, e.payload["inputs"]["vol_forecast"]) for e in rejects)

    result = run(market, tmp_path, vol={"forecast_scale": 0.25})
    (at, scaled), (same, unscaled) = first_forecast(result), first_forecast(baseline)
    assert (at, scaled) == (same, pytest.approx(0.25 * unscaled))
    # A quarter of the realized vol is below implied: the baseline's entry has no edge left.
    assert result.roles == []
    assert result.gates.by_stage["EDGE"] > 1_000


@pytest.mark.parametrize(
    "cap", ["max_net_delta", "max_net_gamma", "max_net_vega", "max_premium_at_risk"]
)
def test_a_cap_the_entry_would_breach_blocks_it_at_the_greek_stage(market, tmp_path, cap):
    result = run(market, tmp_path, risk={cap: 1e-9})
    assert (result.roles, result.summary.n_fills, result.gates.passed) == ([], 0, 0)
    assert ("GREEK", [cap]) in result.rejections


def test_max_entries_per_session_allows_one_round_trip(baseline, three_entries):
    # The same market gives three entries when three are allowed.
    assert (three_entries.roles, baseline.roles) == ((ENTRY + EXIT) * 3, ENTRY + EXIT)
    assert ("SESSION", ["max_entries_per_session"]) in baseline.rejections


def test_max_daily_loss_stops_new_entries_after_a_loss(market, tmp_path, three_entries):
    # Three entries allowed, as in `three_entries`, but any realized loss uses up the budget.
    result = run(market, tmp_path, risk={"max_entries_per_session": 3, "max_daily_loss": 1e-9})
    assert (three_entries.roles, result.roles) == ((ENTRY + EXIT) * 3, ENTRY + EXIT)
    assert result.first("PNL").payload["realized_pnl"] < 0.0
    assert ("OPERATIONAL", ["daily_loss_budget"]) in result.rejections
    assert "max_entries_per_session" not in result.gates.by_rule


def test_dry_run_journals_the_intent_and_submits_nothing(market, tmp_path, baseline):
    result = run(market, tmp_path, dry_run=True)
    intent, live = result.first("GREEK_PASSED"), baseline.first("GREEK_PASSED")
    orders = result.first("DRY_RUN_INTENT").payload["orders"]
    assert (result.roles, result.summary.n_fills, result.reasons) == ([], 0, ["dry_run"])
    # The same decision the live path made, at the same time, with the orders it would send.
    assert (intent.payload, intent.ts_ns) == (live.payload, live.ts_ns)
    prices = [intent.payload["long"]["ask"], intent.payload["short"]["bid"]]
    assert [(o["role"], o["price"]) for o in orders] == list(zip(ENTRY, prices))
    # The intent used the session's one entry.
    assert result.gates.by_rule["max_entries_per_session"] > 1_000


def test_same_backtest_writes_byte_identical_journals(market, tmp_path, baseline):
    again = run(market, tmp_path)
    first, second = ((r.summary.run_dir / "journal.jsonl").read_bytes() for r in (baseline, again))
    assert first and first == second


# -- leg risk, refused orders, partial fills (fault injection) ------------------------------


@pytest.mark.parametrize(
    ("fault", "roles"),
    [
        ({"short_gone": True}, ["long_entry", "long_exit"]),
        ({"short_entry": REJECTED_BY_VENUE}, ["long_entry", "short_entry", "long_exit"]),
    ],
    ids=["short-bid-gone", "short-entry-rejected"],
)
def test_leg_risk_long_fills_and_short_cannot_so_the_long_is_unwound(
    market, tmp_path, fault, roles
):
    result = run(market, tmp_path, fault=fault)
    pnl, debit = result.first("PNL").payload, result.first("GREEK_PASSED").payload["exec_debit"]
    assert (result.roles, result.reasons) == (roles, ["submit", "leg_risk", "exit_fill"])
    assert (pnl["exit_reason"], pnl["entry_debit"]) == ("leg_risk", None)
    # Measured against the debit it meant to pay, so leg risk stays inside the T7 regression.
    lost = pnl["realized_pnl"] / (debit * pnl["qty"]) * 1e4
    assert 0.0 > pnl["edge_realized_bps"] == pytest.approx(lost)
    assert (result.summary.n_fills, result.summary.n_open_positions) == (2, 0)


@pytest.mark.parametrize(
    ("twin", "reason", "refusal"),
    [
        (MISSES_THE_ASK, "entry_no_fill", []),
        (REJECTED_BY_VENUE, "order_rejected", [("ORDER_REJECTED", "LIFECYCLE", "long_entry")]),
        (DENIED_BY_RISK_ENGINE, "order_denied", [("ORDER_DENIED", "RISK_ENGINE", "long_entry")]),
    ],
    ids=["unfilled", "rejected", "denied"],
)
def test_unfilled_long_entry_uses_the_sessions_entry_and_no_second_order_is_sent(
    market, tmp_path, twin, reason, refusal
):
    result = run(market, tmp_path, fault={"long_entry": twin})
    refused = [e for e in result.entries if e.level == "WARNING"]
    assert (result.roles, result.reasons) == (["long_entry"], ["submit", reason])
    assert (result.summary.n_fills, result.payloads("PNL")) == (0, [])
    # The attempt was the session's one entry: every later slice stops at the SESSION gate.
    assert result.gates.passed == 1
    assert result.gates.by_rule["max_entries_per_session"] > 1_000
    assert [(e.payload["event"], e.stage.value, e.payload["role"]) for e in refused] == refusal
    assert result.first("STRATEGY_STOP").payload["state"] == StrategyState.FLAT.value


def test_leg_risk_short_leg_fills_less_than_the_long_so_both_are_unwound(tmp_path, baseline):
    # A market that displays 0.2 a side, half that on the short leg's bid, and a long entry that
    # asks for more than either.
    thin, short = build(tmp_path / "thin", displayed_size=0.2), baseline.short_id
    catalog = edited(thin, tmp_path / "catalog", lambda i: i == short, partial(requote, bid=0.1))
    result = run(catalog, tmp_path, fault={"long_entry": OVERSIZED})
    # Long 0.2 against a short of 0.1 is not the structure: the short is bought back first.
    assert result.fills == list(zip(ENTRY + EXIT, [0.2, 0.1, 0.1, 0.2]))
    assert result.reasons == ["submit", "leg_risk", "exit_fill"]
    assert result.first("PNL").payload["entry_debit"] is None
    assert result.summary.n_open_positions == 0


def test_exit_retries_on_following_slices_one_order_at_a_time_until_flat(tmp_path, baseline):
    # In with 0.2 a leg, then every book shows 0.1: no leg can leave in one order.
    thin, halved = build(tmp_path / "thin", displayed_size=0.2), partial(requote, bid=0.1, ask=0.1)
    after = baseline.entered_ns
    catalog = edited(thin, tmp_path / "catalog", lambda i: i != PERP, halved, after=after)
    result = run(catalog, tmp_path, fault={"long_entry": OVERSIZED})
    # The profile asks for 0.1. The long filled 0.2, so 0.2 is what the short had to cover.
    entry = [("long_entry", 0.2), ("short_entry", 0.2)]
    assert result.fills == entry + [(role, 0.1) for role in EXIT for _ in range(2)]
    # An attempt that finds no size is tried again on a later slice, never twice on one, and
    # the long is not offered until the short is flat.
    exits = [e for e in result.entries if e.payload["event"] == "ORDER_SUBMIT"][2:]
    assert len({(e.ts_ns, e.payload["role"]) for e in exits}) == len(exits) > 4
    assert result.roles[2:] == sorted(result.roles[2:], reverse=True)
    assert result.reasons == STOPPED_OUT
    assert (result.first("PNL").payload["qty"], result.summary.n_open_positions) == (0.2, 0)


# -- series roll ----------------------------------------------------------------------------


def test_roll_selects_the_next_series_and_resets_the_session(two_sessions, tmp_path):
    result = run(two_sessions, tmp_path)
    series = [p["series"] for p in result.payloads("SERIES_SELECTED")]
    assert [name[-20:] for name in series] == ["2026-05-19T08:00:00Z", "2026-05-19T11:00:00Z"]
    # One entry per session with the default cap: the roll gave the second session its own.
    longs = [p["long"]["instrument_id"] for p in result.payloads("GREEK_PASSED")]
    assert [instrument_id.split("-")[2][-3:] for instrument_id in longs] == ["000", "500"]
    assert (result.roles, result.summary.n_open_positions) == ((ENTRY + EXIT) * 2, 0)
    # A summary at the roll and one at stop, each counting only its own session.
    assert [p["passed"] for p in result.payloads("GATE_SUMMARY")] == [1, 1]


def test_round_trip_open_at_expiry_journals_expired_open_and_stands_down(stranded):
    # The backtest engine never settles an expired option and a live FSM cannot see the venue's
    # settlement, so the strategy stops trading with a position it cannot value.
    expired = stranded.first("EXPIRED_OPEN")
    assert (expired.level, expired.ts.time().isoformat()) == ("ERROR", "08:00:01")
    assert expired.payload["short"] == stranded.short_id
    last = stranded.payloads("FSM_TRANSITION")[-1]
    assert (last["from"], last["to"], last["reason"]) == ("Exiting", "Flat", "expired")
    # The next series was selected and every slice of it refused: no second entry.
    next_session = stranded.payloads("GATE_SUMMARY")[1]
    assert next_session["by_rule"] == {"expired_open": next_session["evaluations"]}
    assert next_session["evaluations"] > 9_000
    # Two series, one intent in the whole run, and nothing after the expiry carries its id.
    assert [len(stranded.payloads(e)) for e in ("SERIES_SELECTED", "GREEK_PASSED")] == [2, 1]
    assert not any(e.ref_id for e in stranded.entries if e.ts > expired.ts)


def test_no_next_series_after_expiry_is_journalled_and_the_strategy_goes_idle(tmp_path, later):
    # The only series expires at 08:00; from 08:00:10 the underlying alone goes on quoting.
    catalog = build(tmp_path / "catalog", end="2026-05-19T08:00:00Z")
    graft(catalog, later, options=False)
    result = run(catalog, tmp_path)
    # It does not fall back to the expired series, or to anything else. Journalled at the roll
    # alert, a second after expiry, and nothing is evaluated from then on.
    assert len(result.payloads("SERIES_SELECTED")) == 1
    assert result.first("NO_SERIES").ts.time().isoformat() == "08:00:01"
    at_roll, at_stop = result.payloads("GATE_SUMMARY")
    assert at_roll["evaluations"] > 9_000
    assert at_stop["evaluations"] == 0
