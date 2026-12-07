"""The one strategy: a debit call vertical on the nearest expiry, traded as two leg orders.

A naive, transparent baseline with no demonstrated edge. It buys the call nearest the forward
and sells the call `strike_width` above it when a Black-76 value at a realized-vol forecast
beats the executable debit after fees and the exit half-spread. What matters is that every
number it journals is honest, not that it makes money.

NautilusTrader owns the clock, chain snapshots, orders and positions (T1). This file gathers
facts, asks `gates.evaluate_gates`, and works two leg orders. No mode flag (T4): `dry_run` only
means "journal the intent, do not submit". Nothing here knows a venue (hard rule 1).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import timedelta
from typing import Any

from nautilus_trader.common.component import TimeEvent
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import (
    InstrumentClass,
    OptionKind,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from nautilus_trader.model.events import OrderDenied, OrderEvent, OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, Venue
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.trading.strategy import Strategy

from nautilus_zerodte.costs import capped_fee_per_contract
from nautilus_zerodte.gates import (
    GateInputs,
    GateLimits,
    GateResult,
    GateStage,
    StrategyState,
    evaluate_gates,
)
from nautilus_zerodte.journal import Journal
from nautilus_zerodte.pricing import SECONDS_PER_YEAR, RealizedVol, black76_price

NS_PER_SEC = 1_000_000_000
GREEKS = ("delta", "gamma", "vega")


class ZeroDteStrategyConfig(StrategyConfig, frozen=True):
    """Exactly the keys `config.strategy_kwargs` returns. No defaults: a missing limit fails."""

    # The name part only; the engine joins it to `order_id_tag`. Redeclared as str: upstream
    # annotates it StrategyId, and on 1.231.0 a decoded StrategyId makes Strategy.__init__ raise.
    strategy_id: str
    # Redeclared to drop upstream's default of None, which names the strategy "<name>-None".
    order_id_tag: str
    journal_path: str
    dry_run: bool
    venue: str
    underlying_id: str
    option_underlying: str
    option_settlement: str
    strike_width: float
    order_qty: float
    chain_snapshot_interval_ms: int
    min_edge_after_cost_bps: float
    max_leg_spread_pct: float
    min_hours_to_expiry: float
    max_hours_to_expiry: float
    max_quote_age_secs: float
    max_leg_quote_age_secs: float
    max_greeks_age_secs: float
    max_net_delta: float
    max_net_gamma: float
    max_net_vega: float
    max_premium_at_risk: float
    max_daily_loss: float
    max_entries_per_session: int
    take_profit_pct: float
    stop_loss_pct: float
    flatten_minutes_before_expiry: int
    vol_sample_secs: int
    vol_lookback_secs: int
    vol_min_samples: int
    vol_forecast_scale: float
    fee_premium_cap_rate: float


@dataclass(frozen=True, slots=True)
class Leg:
    """One leg fit to enter on: a fresh two-sided quote, fresh greeks, its contract terms."""

    instrument_id: InstrumentId
    strike: float
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    delta: float
    gamma: float
    vega: float
    forward: float
    taker_fee: float  # flat fee per contract, before the premium cap
    multiplier: float


@dataclass(frozen=True, slots=True)
class Pricing:
    """The vertical per 1 contract, in the premium's currency."""

    exec_debit: float
    fair_debit: float
    entry_fees: float
    exit_half_spread: float
    edge_after_cost_bps: float
    worst_leg_spread_pct: float
    min_size_ratio: float
    premium_at_risk: float


@dataclass(slots=True)
class _RoundTrip:
    """What the FSM remembers between an intent and the return to FLAT."""

    ref: str
    intent: dict[str, Any]
    long_id: InstrumentId
    short_id: InstrumentId
    long_qty: Quantity | None = None  # filled on the long entry; None until its first fill
    long_px: float = 0.0
    entry_debit: float | None = None  # paid per contract; set only when both legs filled
    exit_reason: str | None = None
    blocked: str | None = None
    cash: float = 0.0
    fees: float = 0.0


def read_touch(
    data: Any, *, now_ns: int, max_age_secs: float | None, need: str = "both"
) -> tuple[float, float] | None:
    """(bid, ask) of a leg off a chain slice, or None when it cannot be acted on (T5).

    `need` is the side that must be quoted with size: "both" to enter. An exit names only the
    side it takes ("ask" to buy back, "bid" to sell) and passes `max_age_secs=None`: a far strike
    near expiry often has no bid and a quiet one an old quote, and refusing to close on either
    would strand the position.
    """
    if data is None:
        return None
    quote = data.quote
    bid, ask = float(quote.bid_price), float(quote.ask_price)
    # An empty side arrives as price 0 / size 0.
    bid_ok = bid > 0.0 and float(quote.bid_size) > 0.0
    ask_ok = ask > 0.0 and float(quote.ask_size) > 0.0
    usable = {"both": bid_ok and ask_ok and ask >= bid, "bid": bid_ok, "ask": ask_ok}[need]
    if not usable:
        return None
    if max_age_secs is not None and now_ns - quote.ts_event > max_age_secs * NS_PER_SEC:
        return None
    return bid, ask


def fresh_greeks(data: Any, *, now_ns: int, max_age_secs: float) -> Any:
    """The leg's venue greeks, or None when absent, stale, or without a forward (T5)."""
    greeks = None if data is None else data.greeks
    if greeks is None or greeks.underlying_price is None:
        return None
    return greeks if now_ns - greeks.ts_event <= max_age_secs * NS_PER_SEC else None


def read_leg(
    instrument: Instrument,
    data: Any,
    *,
    now_ns: int,
    max_quote_age_secs: float,
    max_greeks_age_secs: float,
) -> Leg | None:
    """A leg fit to enter on, or None. The slice serves stale data forever, so ages are checked."""
    touch = read_touch(data, now_ns=now_ns, max_age_secs=max_quote_age_secs)
    greeks = fresh_greeks(data, now_ns=now_ns, max_age_secs=max_greeks_age_secs)
    if touch is None or greeks is None:
        return None
    return Leg(
        instrument_id=instrument.id,
        strike=float(instrument.strike_price),
        bid=touch[0],
        ask=touch[1],
        bid_size=float(data.quote.bid_size),
        ask_size=float(data.quote.ask_size),
        delta=greeks.delta,
        gamma=greeks.gamma,
        vega=greeks.vega,
        forward=greeks.underlying_price,
        taker_fee=float(instrument.taker_fee),
        multiplier=float(instrument.multiplier),
    )


def pick_short_strike(strikes: Iterable[float], long_strike: float, width: float) -> float | None:
    """The listed strike nearest `long_strike + width` and strictly above the long strike."""
    above = [strike for strike in strikes if strike > long_strike]
    # Ties go to the lower strike, so the choice does not depend on listing order.
    return min(above, key=lambda k: (abs(k - long_strike - width), k)) if above else None


def premium_in_underlying(instrument: Instrument) -> bool:
    """True when the premium is quoted in the underlying (the inverse case): fair value / forward.

    Decided from the instrument, never from a venue name.
    """
    if instrument.quote_currency != instrument.get_settlement_currency():
        # The risk caps are settlement-currency amounts. A premium in another currency cannot be
        # compared with them, so there is nothing safe to do with this instrument.
        msg = f"{instrument.id} premium is not in its settlement currency; caps cannot be applied"
        raise ValueError(msg)
    return str(instrument.quote_currency) == str(instrument.underlying)


def price_vertical(
    long: Leg,
    short: Leg,
    *,
    t_years: float,
    sigma: float,
    in_underlying: bool,
    fee_cap_rate: float,
    order_qty: float,
) -> Pricing:
    """Edge of buying `long` at its ask and selling `short` at its bid, after every cost."""
    exec_debit = long.ask - short.bid
    if not exec_debit > 0.0:
        msg = f"no positive debit: long ask {long.ask}, short bid {short.bid}"
        raise ValueError(msg)
    # One forward for both legs, so the two fair values are consistent with each other.
    forward = long.forward
    fair_long, fair_short = (
        black76_price(forward=forward, strike=k, t_years=t_years, sigma=sigma, is_call=True)
        / (forward if in_underlying else 1.0)
        for k in (long.strike, short.strike)
    )
    # T7: the same function the backtest venue charges with.
    entry_fees = sum(
        capped_fee_per_contract(premium=premium, flat_fee=leg.taker_fee, cap_rate=fee_cap_rate)
        for leg, premium in ((long, long.ask), (short, short.bid))
    )
    exit_half_spread = 0.5 * ((long.ask - long.bid) + (short.ask - short.bid))
    fair_debit = fair_long - fair_short
    # The exit is assumed to cost the entry's fees again.
    edge = fair_debit - exec_debit - 2.0 * entry_fees - exit_half_spread
    return Pricing(
        exec_debit=exec_debit,
        fair_debit=fair_debit,
        entry_fees=entry_fees,
        exit_half_spread=exit_half_spread,
        edge_after_cost_bps=edge / exec_debit * 1e4,
        worst_leg_spread_pct=max((x.ask - x.bid) / (0.5 * (x.ask + x.bid)) for x in (long, short)),
        min_size_ratio=min(long.ask_size, short.bid_size) / order_qty,
        # The long premium, not the debit: if the short never fills and the long cannot be sold
        # back, that is the loss.
        premium_at_risk=long.ask * order_qty * long.multiplier,
    )


def exit_signal(
    *, entry_debit: float, exit_value: float, take_profit_pct: float, stop_loss_pct: float
) -> str | None:
    """`take_profit`, `stop_loss` or None, from the change in the spread's executable value."""
    if not entry_debit > 0.0:
        return None  # no basis to measure against; the forced flatten still closes it
    change = (exit_value - entry_debit) / entry_debit
    if change >= take_profit_pct:
        return "take_profit"
    return "stop_loss" if change <= -stop_loss_pct else None


def _new_counts() -> dict[str, Any]:
    return {"evaluations": 0, "passed": 0, "by_stage": {}, "by_rule": {}}


class ZeroDteStrategy(Strategy):
    def __init__(self, config: ZeroDteStrategyConfig) -> None:
        super().__init__(config)
        # A lambda, not the bound method: the engine swaps the clock in at registration (T3).
        self._journal = Journal(config.journal_path, now_ns=lambda: self.clock.timestamp_ns())
        # GateLimits fields are config keys of the same name; a rename fails here, loudly.
        self._limits = GateLimits(**{f.name: getattr(config, f.name) for f in fields(GateLimits)})
        self._vol = RealizedVol(
            sample_secs=config.vol_sample_secs, lookback_secs=config.vol_lookback_secs
        )
        self._underlying_id = InstrumentId.from_str(config.underlying_id)
        self._underlying_ts: int | None = None
        self._state = StrategyState.FLAT
        self._trip: _RoundTrip | None = None
        self._working: tuple[ClientOrderId, str] | None = None  # the one live order, its role
        self._intent_n = 0
        # The active series and its latest slice.
        self._series_id: Any = None
        self._expiry_ns = 0
        self._calls: dict[InstrumentId, Instrument] = {}
        self._strikes: dict[float, InstrumentId] = {}
        self._chain: Any = None
        # The session: one series, from its selection to the roll.
        self._entries = 0
        self._session_pnl = 0.0  # realized, net of fees, summed from this strategy's own fills
        self._entries_closed = False
        # Set when the strategy holds positions its FSM is not managing. Never cleared: nothing
        # new is opened until an operator has looked and restarted.
        self._halt: str | None = None
        # Exact counters go out as GATE_SUMMARY; a GATE_REJECT line only when the reason changes.
        self._counts = _new_counts()
        self._last_reject: tuple[str, tuple[str, ...]] | None = None

    # -- lifecycle ---------------------------------------------------------------------------

    def on_start(self) -> None:
        cfg = self.config
        self._record("STRATEGY_START", dry_run=cfg.dry_run, underlying_id=cfg.underlying_id)
        self.subscribe_quote_ticks(self._underlying_id)
        # T6: the journal reaches disk from this timer and from on_stop, never from a callback
        # that carries data or an order event.
        flush = timedelta(seconds=5)
        self.clock.set_timer("journal_flush", flush, callback=lambda _: self._journal.flush())
        # A restart with legs already open: the FSM starts FLAT and would give them no stop and
        # no flatten. It cannot adopt them, so it must not add to them. Any owner on the venue,
        # not only this strategy: live reconciliation files what it finds there under EXTERNAL.
        held = self.cache.positions_open(venue=Venue(cfg.venue))
        if held:
            self._halt = "unmanaged_positions"
            ids = sorted(str(p.instrument_id) for p in held)
            self._record("OPEN_POSITIONS_AT_START", level="ERROR", instrument_ids=ids)
        self._select_series()

    def on_stop(self) -> None:
        # No orders from here: a stop must not open or cross anything on its way out.
        self._gate_summary()
        open_positions = len(self.cache.positions_open(strategy_id=self.id))
        self._record("STRATEGY_STOP", state=self._state.value, open_positions=open_positions)
        self._journal.flush()

    def _select_series(self) -> None:
        cfg, now = self.config, self.clock.timestamp_ns()
        listed = [
            inst
            for inst in self.cache.instruments(venue=Venue(cfg.venue))
            if inst.instrument_class == InstrumentClass.OPTION
            and str(inst.underlying) == cfg.option_underlying
            and inst.get_settlement_currency().code == cfg.option_settlement
            and inst.expiration_ns > now
        ]
        self._series_id = self._chain = None
        self._calls, self._strikes = {}, {}
        if not listed:
            # Never guess a series: with nothing listed there is nothing to trade.
            self._record("NO_SERIES", level="WARNING", underlying=cfg.option_underlying)
            return
        expiry = self._expiry_ns = min(inst.expiration_ns for inst in listed)
        self._calls = {
            inst.id: inst
            for inst in listed
            if inst.expiration_ns == expiry and inst.option_kind == OptionKind.CALL
        }
        self._strikes = {float(inst.strike_price): inst.id for inst in self._calls.values()}
        self._series_id = nautilus_pyo3.OptionSeriesId(
            cfg.venue, cfg.option_underlying, cfg.option_settlement, expiry
        )
        self._record("SERIES_SELECTED", series=str(self._series_id), calls=len(self._calls))
        # Interval mode: a slice fires after all data of its timestamp, so the underlying quote
        # of the same instant has already been seen.
        self.subscribe_option_chain(
            self._series_id, snapshot_interval_ms=cfg.chain_snapshot_interval_ms
        )
        flatten = unix_nanos_to_dt(expiry - cfg.flatten_minutes_before_expiry * 60 * NS_PER_SEC)
        self.clock.set_time_alert("flatten", flatten, self._on_flatten, override=True)
        # A second after expiry, so that `expiration_ns > now` picks the next series, not this.
        roll = unix_nanos_to_dt(expiry + NS_PER_SEC)
        self.clock.set_time_alert("roll", roll, self._on_roll, override=True)

    def _on_roll(self, _event: TimeEvent) -> None:
        self._gate_summary()
        if self._series_id is not None:
            self.unsubscribe_option_chain(self._series_id)
        if self._trip is not None:
            # The series expired with the round trip unfinished. The venue settles what is left;
            # this FSM cannot see that settlement, so it stands down instead of working a dead
            # book or trading on with a position it cannot value.
            trip = self._trip
            self._halt = "expired_open"
            self._record("EXPIRED_OPEN", level="ERROR", long=trip.long_id, short=trip.short_id)
            self._working = None
            self._transition(StrategyState.FLAT, "expired")
            self._trip = None
        self._entries, self._session_pnl, self._entries_closed = 0, 0.0, False
        self._select_series()

    def _on_flatten(self, _event: TimeEvent) -> None:
        # From here to expiry nothing new is opened, whatever the SESSION gate's hours say.
        self._entries_closed = True
        if self._state in (StrategyState.IN_POSITION, StrategyState.PENDING_ENTRY):
            for instrument_id in (self._trip.long_id, self._trip.short_id):
                self.cancel_all_orders(instrument_id)
            self._begin_exit("session_blackout")
        elif self._state is StrategyState.FLAT:
            self._record("FLATTEN_SKIPPED", state=self._state.value, reason="session_blackout")

    # -- data --------------------------------------------------------------------------------

    def on_quote_tick(self, tick: QuoteTick) -> None:
        bid, ask = float(tick.bid_price), float(tick.ask_price)
        if tick.instrument_id != self._underlying_id or not (bid > 0.0 and ask >= bid):
            return  # a one-sided or crossed quote is not a price; the last good one ages out
        self._underlying_ts = tick.ts_event
        self._vol.update(tick.ts_event, 0.5 * (bid + ask))

    def on_option_chain(self, chain: Any) -> None:
        if chain.series_id != self._series_id:
            return
        self._chain = chain
        if self._state is StrategyState.FLAT:
            self._evaluate()
        elif self._state is StrategyState.IN_POSITION:
            self._manage()
        elif self._state is StrategyState.EXITING:
            self._work_exit()

    def _slice_data(self, instrument_id: InstrumentId) -> Any:
        """The latest slice's entry for one of the active series' calls, else None."""
        instrument = self._calls.get(instrument_id)
        if instrument is None or self._chain is None:
            return None
        strike = instrument.strike_price
        # The slice getters take a pyo3 Price only.
        return self._chain.get_call(nautilus_pyo3.Price(float(strike), strike.precision))

    def _touch(
        self, instrument_id: InstrumentId, *, max_age_secs: float | None, need: str = "both"
    ) -> tuple[float, float] | None:
        data, now = self._slice_data(instrument_id), self.clock.timestamp_ns()
        return read_touch(data, now_ns=now, max_age_secs=max_age_secs, need=need)

    def _leg(self, instrument_id: InstrumentId | None) -> Leg | None:
        if instrument_id is None:
            return None
        return read_leg(
            self._calls[instrument_id],
            self._slice_data(instrument_id),
            now_ns=self.clock.timestamp_ns(),
            max_quote_age_secs=self.config.max_leg_quote_age_secs,
            max_greeks_age_secs=self.config.max_greeks_age_secs,
        )

    def _net_greeks(self) -> dict[str, float] | None:
        """Greeks of this strategy's open positions; None when any of them cannot be read (T5).

        Summed here because the engine's portfolio greeks return zeros for these instruments.
        """
        net = dict.fromkeys(GREEKS, 0.0)
        now, max_age = self.clock.timestamp_ns(), self.config.max_greeks_age_secs
        for position in self.cache.positions_open(strategy_id=self.id):
            data = self._slice_data(position.instrument_id)
            greeks = fresh_greeks(data, now_ns=now, max_age_secs=max_age)
            if greeks is None:
                return None
            for name in GREEKS:
                net[name] += position.signed_qty * getattr(greeks, name)
        return net

    # -- evaluation --------------------------------------------------------------------------

    def _gather(self) -> tuple[GateInputs, tuple[Leg, Leg, Pricing] | None]:
        cfg, now = self.config, self.clock.timestamp_ns()
        forecast = self._vol.value(min_samples=cfg.vol_min_samples)
        if forecast is not None:
            forecast *= cfg.vol_forecast_scale
        quote_ts = self._underlying_ts
        quote_age = None if quote_ts is None else (now - quote_ts) / NS_PER_SEC
        facts: dict[str, Any] = {
            "hours_to_expiry": (self._expiry_ns - now) / NS_PER_SEC / 3600.0,
            "entries_this_session": self._entries,
            "underlying_quote_age_secs": quote_age,
            # ts_event is the newest update inside the slice. ts_init is only when the timer cut
            # it, which stays current while the option feed is dead.
            "chain_age_secs": (now - self._chain.ts_event) / NS_PER_SEC,
            "vol_forecast": forecast,
            "session_realized_pnl": self._session_pnl,
        }
        # The long leg is the call at the strike nearest the forward; no forward yet, no leg.
        atm = self._chain.atm_strike
        long_strike = None if atm is None else float(atm)
        short_strike = None
        if long_strike is not None:
            short_strike = pick_short_strike(self._strikes, long_strike, cfg.strike_width)
        long = self._leg(self._strikes.get(long_strike))
        short = self._leg(self._strikes.get(short_strike))
        # A lower strike's ask at or below a higher strike's bid is not a market to trade on.
        legs_ok = long is not None and short is not None and long.ask - short.bid > 0.0
        if not legs_ok or forecast is None:
            return GateInputs(**facts, legs_available=legs_ok), None
        priced = price_vertical(
            long,
            short,
            t_years=(self._expiry_ns - now) / NS_PER_SEC / SECONDS_PER_YEAR,
            sigma=forecast,
            in_underlying=premium_in_underlying(self._calls[long.instrument_id]),
            fee_cap_rate=cfg.fee_premium_cap_rate,
            order_qty=cfg.order_qty,
        )
        net = self._net_greeks()
        projected = None
        if net is not None:
            projected = {
                name: net[name] + cfg.order_qty * (getattr(long, name) - getattr(short, name))
                for name in GREEKS
            }
        inputs = GateInputs(
            **facts,
            legs_available=True,
            worst_leg_spread_pct=priced.worst_leg_spread_pct,
            min_size_ratio=priced.min_size_ratio,
            edge_after_cost_bps=priced.edge_after_cost_bps,
            projected_greeks=projected,
            premium_at_risk=priced.premium_at_risk,
        )
        return inputs, (long, short, priced)

    def _evaluate(self) -> None:
        self._state = StrategyState.EVALUATING
        self._counts["evaluations"] += 1
        inputs = found = error = None
        try:
            if self._halt is not None:
                result = GateResult(False, GateStage.SESSION, (self._halt,))
            elif self._entries_closed:
                result = GateResult(False, GateStage.SESSION, ("session_blackout",))
            else:
                inputs, found = self._gather()
                result = evaluate_gates(inputs, self._limits)
        except Exception as exc:  # noqa: BLE001 - T5: an evaluation that cannot finish rejects
            rule = f"evaluation_exception:{type(exc).__name__}"
            result, error = GateResult(False, GateStage.OPERATIONAL, (rule,)), str(exc)
        if not result.passed:
            # One round trip per slice is noise: back to FLAT without an FSM_TRANSITION line.
            self._state = StrategyState.FLAT
            self._note_reject(result, inputs, error)
            return
        long, short, priced = found
        qty = self.config.order_qty
        self._counts["passed"] += 1
        self._last_reject = None
        self._intent_n += 1
        intent = {
            "long": asdict(long),
            "short": asdict(short),
            "qty": qty,
            "forward": long.forward,
            "vol_forecast": inputs.vol_forecast,
            "hours_to_expiry": inputs.hours_to_expiry,
            "projected_greeks": inputs.projected_greeks,
            **asdict(priced),
        }
        # A counter, never uuid4: the same run must write the same bytes (T2).
        ref = f"{self.id}-{self._intent_n}"
        self._trip = _RoundTrip(ref, intent, long.instrument_id, short.instrument_id)
        self._record("GREEK_PASSED", stage=GateStage.GREEK, **intent)
        # Counted on the attempt, filled or not: the cap then bounds orders sent per session,
        # and an entry that keeps missing cannot fire once a second all day.
        self._entries += 1
        if self.config.dry_run:
            orders = [
                {"role": "long_entry", "instrument_id": long.instrument_id, "price": long.ask},
                {"role": "short_entry", "instrument_id": short.instrument_id, "price": short.bid},
            ]
            self._record("DRY_RUN_INTENT", qty=qty, orders=orders)
            self._transition(StrategyState.FLAT, "dry_run")
            self._trip = None
            return
        self._transition(StrategyState.PENDING_ENTRY, "submit")
        # Long leg first: a filled long with no short is a bounded loss, the reverse is not.
        self._send("long_entry", long.instrument_id, OrderSide.BUY, qty, long.ask)

    def _note_reject(
        self, result: GateResult, inputs: GateInputs | None, error: str | None
    ) -> None:
        stage, rules = result.failed_stage, result.breached_rules
        by_stage, by_rule = self._counts["by_stage"], self._counts["by_rule"]
        by_stage[stage.value] = by_stage.get(stage.value, 0) + 1
        for rule in rules:
            by_rule[rule] = by_rule.get(rule, 0) + 1
        if (stage.value, rules) == self._last_reject:
            return  # same reason as the last slice: counted, not written again
        self._last_reject = (stage.value, rules)
        payload: dict[str, Any] = {"breached_rules": list(rules)}
        if inputs is not None:
            payload["inputs"] = asdict(inputs)
        if error is not None:
            payload["error"] = error
        self._record("GATE_REJECT", stage=stage, **payload)

    def _gate_summary(self) -> None:
        self._record("GATE_SUMMARY", **self._counts)
        # Reset, because journal.gate_report adds the summaries up.
        self._counts = _new_counts()

    # -- orders ------------------------------------------------------------------------------

    def _send(
        self, role: str, instrument_id: InstrumentId, side: OrderSide, qty: float, price: float
    ) -> None:
        instrument = self.cache.instrument(instrument_id)
        order = self.order_factory.limit(
            instrument_id=instrument_id,
            order_side=side,
            quantity=instrument.make_qty(qty),
            price=instrument.make_price(price),
            # IOC limit only: it fills at most the displayed size and always ends closed.
            # MARKET and GTC orders create fills the book never offered (T9).
            time_in_force=TimeInForce.IOC,
            # An exit sized from a stale position must not flip it into a naked short.
            reduce_only=role.endswith("_exit"),
        )
        self._working = (order.client_order_id, role)
        self._record(
            "ORDER_SUBMIT",
            role=role,
            instrument_id=instrument_id,
            side=side.name,
            qty=float(order.quantity),
            price=float(order.price),
            reduce_only=order.is_reduce_only,
            client_order_id=order.client_order_id,
        )
        self.submit_order(order)

    def _role(self, client_order_id: ClientOrderId) -> str | None:
        working = self._working
        return working[1] if working is not None and working[0] == client_order_id else None

    def on_order_filled(self, event: OrderFilled) -> None:
        role = self._role(event.client_order_id)
        self._record(
            "FILL",
            stage=GateStage.FILL,
            role=role,
            instrument_id=event.instrument_id,
            side=event.order_side.name,
            qty=float(event.last_qty),
            price=float(event.last_px),
            commission=float(event.commission),
            commission_currency=event.commission.currency.code,
            client_order_id=event.client_order_id,
        )
        if role is None:
            return  # not an order of this FSM: journalled, and it moves nothing
        trip = self._trip
        instrument = self.cache.instrument(event.instrument_id)
        notional = float(event.last_qty) * float(instrument.multiplier) * float(event.last_px)
        trip.cash += notional if event.order_side == OrderSide.SELL else -notional
        # ponytail: fees are netted against premium as if in one currency. Ceiling: true for an
        # option charged in its premium currency, which is every instrument traded so far; the
        # FILL entry records the fee's currency. Upgrade: convert, or reject the instrument.
        trip.fees += float(event.commission)
        if role == "long_entry":
            trip.long_qty = self.cache.order(event.client_order_id).filled_qty

    def on_order_rejected(self, event: OrderRejected) -> None:
        self._record_refusal("ORDER_REJECTED", GateStage.LIFECYCLE, event)

    def on_order_denied(self, event: OrderDenied) -> None:
        self._record_refusal("ORDER_DENIED", GateStage.RISK_ENGINE, event)

    def _record_refusal(self, name: str, stage: GateStage, event: OrderEvent) -> None:
        self._record(
            name,
            stage=stage,
            level="WARNING",
            role=self._role(event.client_order_id),
            instrument_id=event.instrument_id,
            client_order_id=event.client_order_id,
            reason=str(event.reason),
        )

    def on_order_event(self, event: OrderEvent) -> None:
        # Runs after every specific handler. One place decides what a finished order means,
        # whichever event finished it: filled, canceled, expired, rejected or denied.
        role = self._role(event.client_order_id)
        order = self.cache.order(event.client_order_id)
        # No order yet for the OrderInitialized that submit_order publishes before caching it.
        if role is None or order is None or not order.is_closed:
            return
        self._working = None
        if self._state is StrategyState.EXITING:
            # Go on at once only after a full fill. Anything else waits for the next slice:
            # resending into the same book at the same instant would spin.
            if order.status == OrderStatus.FILLED:
                self._work_exit()
        elif role == "long_entry":
            self._long_entry_done(order)
        elif role == "short_entry":
            self._short_entry_done(order)

    def _long_entry_done(self, order: Order) -> None:
        if self._trip.long_qty is None:
            refused = {OrderStatus.REJECTED: "order_rejected", OrderStatus.DENIED: "order_denied"}
            self._transition(StrategyState.FLAT, refused.get(order.status, "entry_no_fill"))
            self._trip = None
            return
        self._trip.long_px = float(order.avg_px)
        # The short leg's book as it is now, not as it was when the gates ran.
        max_age = self.config.max_leg_quote_age_secs
        touch = self._touch(self._trip.short_id, max_age_secs=max_age)
        if touch is None:
            self._begin_exit("leg_risk")
            return
        qty = float(self._trip.long_qty)
        self._send("short_entry", self._trip.short_id, OrderSide.SELL, qty, touch[0])

    def _short_entry_done(self, order: Order) -> None:
        if order.filled_qty != self._trip.long_qty:
            # Unfilled, part filled, rejected or denied: not the intended structure. Unwind.
            self._begin_exit("leg_risk")
            return
        self._trip.entry_debit = self._trip.long_px - float(order.avg_px)
        self._transition(StrategyState.IN_POSITION, "entry_fill")

    # -- position ----------------------------------------------------------------------------

    def _manage(self) -> None:
        trip, cfg = self._trip, self.config
        # The exit sells the long at its bid and buys the short at its ask: only those two sides
        # are needed, so a short whose bid has vanished does not switch the stop off.
        max_age = cfg.max_leg_quote_age_secs
        long = self._touch(trip.long_id, max_age_secs=max_age, need="bid")
        short = self._touch(trip.short_id, max_age_secs=max_age, need="ask")
        if long is None or short is None:
            return  # no honest exit value this slice; the flatten alert stays armed
        reason = exit_signal(
            entry_debit=trip.entry_debit,
            exit_value=long[0] - short[1],
            take_profit_pct=cfg.take_profit_pct,
            stop_loss_pct=cfg.stop_loss_pct,
        )
        if reason is not None:
            self._begin_exit(reason)

    def _begin_exit(self, reason: str) -> None:
        self._trip.exit_reason = reason
        self._transition(StrategyState.EXITING, reason)
        self._work_exit()

    def _work_exit(self) -> None:
        """One step of the unwind, one working order at a time."""
        cache, sid, trip = self.cache, self.id, self._trip
        if (
            self._working
            or cache.orders_open(strategy_id=sid)
            or cache.orders_inflight(strategy_id=sid)
        ):
            return
        # Only the two legs this round trip opened. Anything else the strategy holds was not
        # opened here, has no cost basis in this trip's PnL, and is left alone.
        legs = (trip.long_id, trip.short_id)
        positions = [p for p in cache.positions_open(strategy_id=sid) if p.instrument_id in legs]
        if not positions:
            self._finish_round_trip()
            return
        # Never hold a naked short: every short is bought back before any long is sold.
        shorts = [p for p in positions if p.signed_qty < 0]
        position = min(shorts or positions, key=lambda p: str(p.instrument_id))
        # Only the side taken, and no age limit: see read_touch.
        need = "ask" if position.signed_qty < 0 else "bid"
        touch = self._touch(position.instrument_id, max_age_secs=None, need=need)
        if touch is None:
            # A long left to expire is a bounded loss, and the ordering keeps any short covered.
            blocked = str(position.instrument_id)
            if blocked != trip.blocked:
                trip.blocked = blocked
                self._record("EXIT_BLOCKED", level="WARNING", instrument_id=blocked)
            return
        trip.blocked = None
        qty = float(position.quantity)
        if position.signed_qty < 0:
            self._send("short_exit", position.instrument_id, OrderSide.BUY, qty, touch[1])
        else:
            self._send("long_exit", position.instrument_id, OrderSide.SELL, qty, touch[0])

    def _finish_round_trip(self) -> None:
        trip = self._trip
        if trip.long_qty is None:
            # Flattened while the entry was still working, and it never filled.
            self._transition(StrategyState.FLAT, "entry_no_fill")
            self._trip = None
            return
        realized = trip.cash - trip.fees
        qty = float(trip.long_qty) * float(self.cache.instrument(trip.long_id).multiplier)
        # A structure that never completed has no entry debit. Its result is still measured
        # against the debit it meant to pay, so leg risk stays inside the T7 regression.
        basis = trip.intent["exec_debit"] if trip.entry_debit is None else trip.entry_debit
        self._transition(StrategyState.FLAT, "exit_fill")
        self._record(
            "PNL",
            stage=GateStage.PNL,
            exit_reason=trip.exit_reason,
            realized_pnl=realized,
            commissions=trip.fees,
            entry_debit=trip.entry_debit,
            qty=qty,
            edge_predicted_bps=trip.intent["edge_after_cost_bps"],
            edge_realized_bps=realized / (basis * qty) * 1e4,
        )
        self._session_pnl += realized
        self._trip = None

    # -- journal -----------------------------------------------------------------------------

    def _transition(self, to: StrategyState, reason: str) -> None:
        self._record("FSM_TRANSITION", **{"from": self._state.value, "to": to.value}, reason=reason)
        self._state = to

    def _record(
        self,
        event: str,
        *,
        stage: GateStage = GateStage.LIFECYCLE,
        level: str = "INFO",
        **payload: Any,
    ) -> None:
        ref = None if self._trip is None else self._trip.ref
        self._journal.record(
            stage, {"event": event, **payload}, ref_id=ref, strategy_id=str(self.id), level=level
        )
