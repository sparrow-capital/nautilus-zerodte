"""The strategy's pure helpers: leg availability, strike selection, edge arithmetic, exits.

No engine here. Behaviour that needs orders and a clock is in test_strategy_backtest.py.
"""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace

import pytest

from nautilus_zerodte.config import strategy_kwargs
from nautilus_zerodte.costs import capped_fee_per_contract
from nautilus_zerodte.pricing import black76_price
from nautilus_zerodte.strategy import (
    Leg,
    ZeroDteStrategyConfig,
    exit_signal,
    pick_short_strike,
    premium_in_underlying,
    price_vertical,
    read_leg,
    read_touch,
)
from nautilus_zerodte.synthetic import synthetic_option

NS = 1_000_000_000
NOW = 1_000 * NS
MAX_QUOTE_AGE = 60.0
MAX_GREEKS_AGE = 30.0
TOUCH = (0.0050, 0.0052)
touch = partial(read_touch, now_ns=NOW, max_age_secs=MAX_QUOTE_AGE)
AGES = {"max_quote_age_secs": MAX_QUOTE_AGE, "max_greeks_age_secs": MAX_GREEKS_AGE}
leg = partial(read_leg, now_ns=NOW, **AGES)


def slice_entry(*, quote_age=0.0, greeks_age=0.0, forward=72_000.0, has_greeks=True, **book):
    """What a chain slice hands back for one strike: a quote, and greeks or None."""
    sides = {"bid_price": TOUCH[0], "ask_price": TOUCH[1], "bid_size": 5.0, "ask_size": 5.0} | book
    quote = SimpleNamespace(**sides, ts_event=NOW - int(quote_age * NS))
    values = {"delta": 0.5, "gamma": 0.0004, "vega": 4.5, "underlying_price": forward}
    greeks = SimpleNamespace(**values, ts_event=NOW - int(greeks_age * NS))
    return SimpleNamespace(quote=quote, greeks=greeks if has_greeks else None)


def call(strike=72_000):
    return synthetic_option(strike, is_call=True, expiry_ns=2_000 * NS, activation_ns=0)


def test_config_has_no_defaults_so_a_missing_limit_is_an_error(app_config, tmp_path):
    kwargs = strategy_kwargs(app_config, journal_path=tmp_path / "journal.jsonl", dry_run=False)
    # The tag as well: upstream defaults it to None, which names the strategy "<name>-None".
    assert "order_id_tag" in kwargs
    for key in kwargs:
        incomplete = {name: value for name, value in kwargs.items() if name != key}
        with pytest.raises(TypeError, match=key):
            ZeroDteStrategyConfig(**incomplete)


# -- leg availability (fail closed) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("book", "usable_for"),
    [
        pytest.param({}, {"both", "bid", "ask"}, id="two-sided"),
        pytest.param({"bid_price": 0.0, "bid_size": 0.0}, {"ask"}, id="no-bid"),
        pytest.param({"bid_size": 0.0}, {"ask"}, id="bid-without-size"),
        pytest.param({"bid_price": float("nan")}, {"ask"}, id="nan-bid"),
        pytest.param({"ask_price": 0.0, "ask_size": 0.0}, {"bid"}, id="no-ask"),
        pytest.param({"ask_size": 0.0}, {"bid"}, id="ask-without-size"),
        pytest.param({"bid_price": 0.0053}, {"bid", "ask"}, id="crossed"),
    ],
)
def test_touch_needs_both_sides_to_enter_and_only_the_side_taken_to_exit(book, usable_for):
    data = slice_entry(**book)
    assert {need for need in ("both", "bid", "ask") if touch(data, need=need)} == usable_for
    # Not naming a side is the strict case, so a caller that forgets cannot enter one-sided.
    assert bool(touch(data)) == ("both" in usable_for)


def test_touch_is_none_for_a_missing_or_stale_quote_unless_the_age_check_is_skipped():
    stale = slice_entry(quote_age=MAX_QUOTE_AGE + 1.0)
    assert touch(slice_entry(quote_age=MAX_QUOTE_AGE)) == TOUCH
    assert touch(stale) is None
    # An exit passes None: it must be able to close on a quiet strike's old quote.
    assert touch(stale, max_age_secs=None) == TOUCH
    assert touch(None) is None


def test_leg_carries_the_quote_the_greeks_and_the_contract_terms():
    # Both ages exactly at their limits: still fresh.
    ages = {"quote_age": MAX_QUOTE_AGE, "greeks_age": MAX_GREEKS_AGE}
    found = leg(call(73_000), slice_entry(bid_size=3.0, ask_size=4.0, **ages))
    assert (found.instrument_id, found.strike) == (call(73_000).id, 73_000.0)
    assert (found.bid, found.ask, found.bid_size, found.ask_size) == (*TOUCH, 3.0, 4.0)
    assert (found.delta, found.gamma, found.vega, found.forward) == (0.5, 0.0004, 4.5, 72_000.0)
    assert (found.taker_fee, found.multiplier) == (0.0003, 1.0)


@pytest.mark.parametrize(
    "defect",
    [
        pytest.param({"has_greeks": False}, id="missing-greeks"),
        pytest.param({"greeks_age": MAX_GREEKS_AGE + 1.0}, id="stale-greeks"),
        pytest.param({"forward": None}, id="no-forward"),
        pytest.param({"quote_age": MAX_QUOTE_AGE + 1.0}, id="stale-quote"),
        pytest.param({"bid_price": 0.0, "bid_size": 0.0}, id="one-sided-book"),
    ],
)
def test_leg_is_unavailable_when_any_part_of_it_is_missing_or_stale(defect):
    assert leg(call(), slice_entry(**defect)) is None
    assert leg(call(), None) is None


# -- strike selection, premium currency, edge arithmetic, exits -----------------------------

STRIKES = [70_000.0, 71_000.0, 72_000.0, 73_000.0, 74_000.0]


@pytest.mark.parametrize(
    ("long", "width", "short"),
    [
        pytest.param(72_000.0, 1_000.0, 73_000.0, id="exact"),
        pytest.param(70_000.0, 2_900.0, 73_000.0, id="nearest"),
        # The nearest listed strike to 72_000 + 100 is 72_000 itself; it is not a vertical.
        pytest.param(72_000.0, 100.0, 73_000.0, id="strictly-above"),
        pytest.param(71_000.0, 1_500.0, 72_000.0, id="tie-goes-to-the-lower"),
        pytest.param(74_000.0, 1_000.0, None, id="nothing-above"),
    ],
)
def test_short_strike_is_the_listed_strike_nearest_the_long_plus_the_width(long, width, short):
    assert pick_short_strike(STRIKES, long, width) == short
    # Listing order must not matter.
    assert pick_short_strike(reversed(STRIKES), long, width) == short


def test_premium_currency_is_read_from_the_instrument_and_must_be_the_settlement_currency():
    def instrument(underlying, quote, settlement):
        terms = {"id": "TEST-OPTION.VENUE", "underlying": underlying, "quote_currency": quote}
        return SimpleNamespace(**terms, get_settlement_currency=lambda: settlement)

    assert premium_in_underlying(call()) is True
    assert premium_in_underlying(instrument("AAA", "AAA", "AAA"))
    assert not premium_in_underlying(instrument("AAA", "BBB", "BBB"))
    # The risk caps are settlement-currency amounts; they cannot judge this premium.
    with pytest.raises(ValueError, match="settlement currency"):
        premium_in_underlying(instrument("AAA", "BBB", "AAA"))


FORWARD = 72_000.0
T_YEARS = 2.5 / (365.0 * 24.0)
SIGMA = 1.2
FLAT_FEE = 0.0003
CAP_RATE = 0.125


def priced_leg(strike, bid, ask, **changes):
    terms = {"bid_size": 5.0, "ask_size": 5.0, "delta": 0.5, "gamma": 0.0004, "vega": 4.5}
    terms |= {"forward": FORWARD, "taker_fee": FLAT_FEE, "multiplier": 1.0}
    return Leg(call(int(strike)).id, strike, bid, ask, **(terms | changes))


LONG = priced_leg(72_000.0, 0.0043, 0.0045)
SHORT = priced_leg(73_000.0, 0.0005, 0.0006)


def price(long=LONG, short=SHORT, **changes):
    terms = {"t_years": T_YEARS, "sigma": SIGMA, "in_underlying": True}
    terms |= {"fee_cap_rate": CAP_RATE, "order_qty": 0.1}
    return price_vertical(long, short, **(terms | changes))


def test_edge_crosses_both_spreads_charges_fees_twice_and_the_exit_half_spread():
    result = price()
    # T7 parity: the long leg pays the flat fee, the cheap short leg hits the premium cap.
    short_fee = capped_fee_per_contract(premium=0.0005, flat_fee=FLAT_FEE, cap_rate=CAP_RATE)
    half_spread = 0.5 * ((0.0045 - 0.0043) + (0.0006 - 0.0005))
    edge = result.fair_debit - 0.0040 - 2.0 * (FLAT_FEE + short_fee) - half_spread
    assert result.exec_debit == pytest.approx(0.0045 - 0.0005)
    assert short_fee == pytest.approx(0.0000625)
    assert result.entry_fees == pytest.approx(FLAT_FEE + short_fee)
    assert result.exit_half_spread == pytest.approx(half_spread)
    assert result.edge_after_cost_bps == pytest.approx(edge / 0.0040 * 1e4)


def test_fair_debit_is_black76_at_the_forecast_divided_by_the_forward_for_inverse_premium():
    model = {"forward": FORWARD, "t_years": T_YEARS, "sigma": SIGMA, "is_call": True}
    usd = black76_price(strike=72_000.0, **model) - black76_price(strike=73_000.0, **model)
    assert price(in_underlying=True).fair_debit == pytest.approx(usd / FORWARD)
    assert price(in_underlying=False).fair_debit == pytest.approx(usd)
    assert price(sigma=0.3).edge_after_cost_bps < 0.0 < price().edge_after_cost_bps


def test_liquidity_fee_and_risk_facts_come_from_each_leg_and_the_side_being_taken():
    long = priced_leg(72_000.0, 0.0043, 0.0045, ask_size=0.3, bid_size=9.0, multiplier=100.0)
    short = priced_leg(73_000.0, 0.0005, 0.0006, bid_size=0.2, ask_size=9.0)
    cheap_short = priced_leg(73_000.0, 0.0030, 0.0031, taker_fee=0.0001)
    result = price(long, short, order_qty=2.0)
    # The buy takes the long's ask, the sell takes the short's bid.
    assert result.min_size_ratio == pytest.approx(0.2 / 2.0)
    assert result.worst_leg_spread_pct == pytest.approx(0.0001 / 0.00055)
    assert result.premium_at_risk == pytest.approx(0.0045 * 2.0 * 100.0)  # the long's ask
    assert price(short=cheap_short).entry_fees == pytest.approx(FLAT_FEE + 0.0001)


@pytest.mark.parametrize("short_bid", [0.0045, 0.0050])
def test_a_vertical_without_a_positive_debit_is_refused_not_divided_by(short_bid):
    with pytest.raises(ValueError, match="no positive debit"):
        price(short=priced_leg(73_000.0, short_bid, short_bid + 0.0001))


@pytest.mark.parametrize(
    ("debit", "value", "expected"),
    [
        (0.0040, 0.0060, "take_profit"),
        (0.0040, 0.0059, None),
        (0.0040, 0.0021, None),
        (0.0040, 0.0020, "stop_loss"),
        (0.0040, -0.0010, "stop_loss"),
        # No basis to measure against; the forced flatten still closes it.
        (0.0, 0.0100, None),
        (-0.0010, 0.0100, None),
    ],
)
def test_exit_signal_compares_the_change_in_value_with_the_entry_debit(debit, value, expected):
    caps = {"take_profit_pct": 0.5, "stop_loss_pct": 0.5}
    assert exit_signal(entry_debit=debit, exit_value=value, **caps) == expected
