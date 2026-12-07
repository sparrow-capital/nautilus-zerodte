"""Black-76 and the realized-vol estimator, checked against values worked out independently."""

from __future__ import annotations

import math
import random

import pytest

from nautilus_zerodte.pricing import Black76Greeks, RealizedVol, black76_greeks, black76_price

YEAR_SECS = 365 * 24 * 3600
SIX_HOURS = 6 / (24 * 365)
NAN = math.nan

# (forward, strike, t_years, sigma): in, at and out of the money, long and 0DTE horizons.
ON_GRID = pytest.mark.parametrize(
    ("f", "k", "t", "s"),
    [
        (100.0, 100.0, 1.0, 0.2),
        (100.0, 80.0, 0.5, 0.35),
        (100.0, 130.0, 0.25, 0.6),
        (72_000.0, 72_000.0, SIX_HOURS, 0.6),
        (72_000.0, 71_000.0, SIX_HOURS, 0.45),
        (72_000.0, 73_500.0, SIX_HOURS, 1.2),
    ],
)


def price(f: float, k: float, t: float, s: float, *, is_call: bool) -> float:
    return black76_price(forward=f, strike=k, t_years=t, sigma=s, is_call=is_call)


def greeks(f: float, k: float, t: float, s: float, *, is_call: bool) -> Black76Greeks:
    return black76_greeks(forward=f, strike=k, t_years=t, sigma=s, is_call=is_call)


def test_at_the_money_price_matches_the_closed_form_and_hulls_example() -> None:
    # With F == K, d1 = -d2 = sigma*sqrt(T)/2, so call = put = F * erf(sigma*sqrt(T) / (2*sqrt2)).
    expected = 100.0 * math.erf(0.2 / (2.0 * math.sqrt(2.0)))
    assert expected == pytest.approx(7.9655674554, abs=1e-9)
    for is_call in (True, False):
        assert price(100.0, 100.0, 1.0, 0.2, is_call=is_call) == pytest.approx(expected, abs=1e-12)
    # Hull, "Options, Futures, and Other Derivatives": a 4-month European put on a futures
    # price of 20, strike 20, vol 25%, rate 9% is worth 1.12. Ours is undiscounted.
    undiscounted = price(20.0, 20.0, 4 / 12, 0.25, is_call=False)
    assert undiscounted * math.exp(-0.09 * 4 / 12) == pytest.approx(1.12, abs=0.005)


def test_out_of_the_money_0dte_put_matches_an_independent_calculation() -> None:
    def phi(x: float) -> float:  # via erf, deliberately not the erfc form the implementation uses
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    forward, strike, t, sigma = 72_000.0, 71_000.0, SIX_HOURS, 0.6
    vol_t = sigma * math.sqrt(t)
    d1 = math.log(forward / strike) / vol_t + vol_t / 2.0
    expected = strike * phi(vol_t - d1) - forward * phi(-d1)
    assert 50.0 < expected < 150.0, "sanity: a few tens of dollars of time value"
    assert price(forward, strike, t, sigma, is_call=False) == pytest.approx(expected, rel=1e-9)


@ON_GRID
def test_put_call_parity_and_never_below_intrinsic(f: float, k: float, t: float, s: float) -> None:
    call, put = price(f, k, t, s, is_call=True), price(f, k, t, s, is_call=False)
    assert call - put == pytest.approx(f - k, abs=1e-9 * f)
    assert call >= max(f - k, 0.0) and put >= max(k - f, 0.0)


@pytest.mark.parametrize("f", [110.0, 100.0, 90.0])
@pytest.mark.parametrize(("t", "s"), [(0.0, 0.5), (-0.01, 0.5), (0.5, 0.0), (0.5, -0.1)])
def test_at_expiry_or_zero_vol_only_the_exercise_decision_is_left(
    f: float, t: float, s: float
) -> None:
    assert price(f, 100.0, t, s, is_call=True) == max(f - 100.0, 0.0)
    assert price(f, 100.0, t, s, is_call=False) == max(100.0 - f, 0.0)
    # Exactly at the money there is nothing to exercise, for either side.
    call_delta, put_delta = float(f > 100.0), -float(f < 100.0)
    assert greeks(f, 100.0, t, s, is_call=True) == Black76Greeks(call_delta, 0.0, 0.0, 0.0)
    assert greeks(f, 100.0, t, s, is_call=False) == Black76Greeks(put_delta, 0.0, 0.0, 0.0)


@pytest.mark.parametrize("fn", [price, greeks])
@pytest.mark.parametrize("t", [0.5, 0.0])
@pytest.mark.parametrize(
    ("f", "k"),
    [(0.0, 100.0), (-1.0, 100.0), (NAN, 100.0), (100.0, 0.0), (100.0, -1.0), (100.0, NAN)],
)
def test_non_positive_or_nan_forward_or_strike_raises(fn, f: float, k: float, t: float) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        fn(f, k, t, 0.5, is_call=True)


@pytest.mark.parametrize("is_call", [True, False])
@ON_GRID
def test_greeks_match_finite_differences_in_their_stated_units(
    f: float, k: float, t: float, s: float, is_call: bool
) -> None:
    g = greeks(f, k, t, s, is_call=is_call)

    def p(*, f: float = f, s: float = s, t: float = t) -> float:
        return price(f, k, t, s, is_call=is_call)

    assert g.gamma > 0.0 and g.vega > 0.0 and g.theta < 0.0
    # Steps small against the width of the distribution (sigma*sqrt(T) is about 1.5% for 0DTE).
    df, ds, dt = f * 1e-5, 1e-4, t * 1e-4
    # delta and gamma per 1.0 of forward
    assert g.delta == pytest.approx((p(f=f + df) - p(f=f - df)) / (2 * df), rel=1e-5)
    assert g.gamma == pytest.approx((p(f=f + df) - 2 * p() + p(f=f - df)) / df**2, rel=1e-3)
    # vega per one vol point (0.01 of sigma)
    assert g.vega == pytest.approx((p(s=s + ds) - p(s=s - ds)) / (2 * ds) * 0.01, rel=1e-5)
    # theta per calendar day: value lost as a day of time to expiry passes
    assert g.theta == pytest.approx((p(t=t - dt) - p(t=t + dt)) / (2 * dt) / 365.0, rel=1e-5)


# --- RealizedVol ---

SAMPLE = 60


def ts(bucket: int, offset_secs: float = 0.0) -> int:
    return int((bucket * SAMPLE + offset_secs) * 1_000_000_000)


def estimator(*mids: float, lookback_secs: int = 3600) -> RealizedVol:
    """An estimator fed one mid per bucket, starting at bucket 0."""
    rv = RealizedVol(sample_secs=SAMPLE, lookback_secs=lookback_secs)
    for bucket, mid in enumerate(mids):
        rv.update(ts(bucket), mid)
    return rv


def single_return_vol(m0: float, m1: float) -> float:
    """Annualised vol of one log return over one sample interval."""
    return abs(math.log(m1 / m0)) * math.sqrt(YEAR_SECS / SAMPLE)


def test_one_return_is_annualised_by_the_sample_interval_on_a_365_day_year() -> None:
    rv = estimator(100.0, 101.0)
    assert rv.value(min_samples=1) == pytest.approx(single_return_vol(100.0, 101.0), rel=1e-12)


@pytest.mark.parametrize("sigma", [0.3, 0.8, 1.5])
def test_recovers_a_constant_vol_path(sigma: float) -> None:
    n = 3000  # standard error of the estimate is sigma / sqrt(2n), about 1.3%
    rng, mids = random.Random(11), [50_000.0]
    for _ in range(n):
        mids.append(mids[-1] * math.exp(rng.gauss(0.0, sigma * math.sqrt(SAMPLE / YEAR_SECS))))
    rv = estimator(*mids, lookback_secs=n * SAMPLE)
    assert rv.value(min_samples=n) == pytest.approx(sigma, rel=0.05)


def test_value_is_none_below_min_samples() -> None:
    assert estimator(100.0).value(min_samples=1) is None, "one mid is zero returns"
    assert estimator(100.0).value(min_samples=0) is None, "min_samples=0 must not divide by zero"
    rv = estimator(100.0, 101.0, 102.0, 103.0, 104.0)  # 5 mids are 4 returns
    assert rv.value(min_samples=5) is None
    assert rv.value(min_samples=4) is not None


@pytest.mark.parametrize("bad_mid", [0.0, -100.0, NAN, math.inf, -math.inf])
def test_bad_mids_are_ignored_and_a_gap_spreads_its_return_over_the_missing_buckets(
    bad_mid: float,
) -> None:
    rv = estimator(100.0, bad_mid, bad_mid)
    assert rv.value(min_samples=1) is None, "a bad mid must not count as a sample"
    # The same 1% move across a 3-bucket gap is 1/sqrt(3) of the vol: an outage lowers the
    # sample count without inflating the estimate.
    rv.update(ts(3), 101.0)
    assert rv.value(min_samples=1) == pytest.approx(single_return_vol(100.0, 101.0) / math.sqrt(3))


def test_only_the_first_mid_in_a_bucket_is_kept_and_late_mids_are_ignored() -> None:
    rv = estimator(100.0)
    rv.update(ts(0, offset_secs=30), 500.0)
    rv.update(ts(1), 101.0)
    rv.update(ts(1, offset_secs=59.9), 1.0)
    rv.update(ts(0), 900.0)  # out of order: an earlier bucket after a later one
    assert rv.value(min_samples=2) is None, "none of the extra mids counts as a sample"
    assert rv.value(min_samples=1) == pytest.approx(single_return_vol(100.0, 101.0))


def test_mids_older_than_the_lookback_are_dropped() -> None:
    rv = estimator(100.0, 110.0, 100.0, 100.0, lookback_secs=3 * SAMPLE)
    assert rv.value(min_samples=3) > 0.0, "a mid exactly one lookback old is still in"
    rv.update(ts(4), 100.0)
    assert rv.value(min_samples=4) is None, "never more returns than the lookback holds"
    assert rv.value(min_samples=3) > 0.0, "the 110 -> 100 return is still inside"
    rv.update(ts(5), 100.0)
    assert rv.value(min_samples=1) == 0.0
    # Bounded by age, not count: after a long outage no pre-outage mid survives.
    rv.update(ts(1000), 100.0)
    assert rv.value(min_samples=1) is None


def test_a_window_must_hold_at_least_one_return() -> None:
    for sample_secs, lookback_secs in ((0, 3600), (-60, 3600), (60, 59)):
        with pytest.raises(ValueError, match="sample_secs"):
            RealizedVol(sample_secs=sample_secs, lookback_secs=lookback_secs)
    # One sample interval is the smallest valid window: it holds the latest return only.
    rv = estimator(100.0, 150.0, 151.0, lookback_secs=SAMPLE)
    assert rv.value(min_samples=1) == pytest.approx(single_return_vol(150.0, 151.0))
