"""Black-76 pricing and a realized-volatility estimator. Pure: no engine imports, no clock."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

SECONDS_PER_YEAR = 365.0 * 24 * 3600


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _require_positive(forward: float, strike: float) -> None:
    # Written as "not >" so NaN is refused too.
    if not (forward > 0.0 and strike > 0.0):
        msg = f"forward and strike must be positive, got {forward=} {strike=}"
        raise ValueError(msg)


def _d1_d2(forward: float, strike: float, t_years: float, sigma: float) -> tuple[float, float]:
    vol_t = sigma * math.sqrt(t_years)
    d1 = (math.log(forward / strike) + 0.5 * vol_t * vol_t) / vol_t
    return d1, d1 - vol_t


def black76_price(
    *, forward: float, strike: float, t_years: float, sigma: float, is_call: bool
) -> float:
    """Undiscounted Black-76 value in the forward's currency.

    At or past expiry, or with zero vol, this is intrinsic value. Rates are ignored: for an
    option that expires within a day the discount factor is one to four decimal places.
    """
    _require_positive(forward, strike)
    if t_years <= 0.0 or sigma <= 0.0:
        return max(forward - strike, 0.0) if is_call else max(strike - forward, 0.0)
    d1, d2 = _d1_d2(forward, strike, t_years, sigma)
    if is_call:
        return forward * _norm_cdf(d1) - strike * _norm_cdf(d2)
    return strike * _norm_cdf(-d2) - forward * _norm_cdf(-d1)


@dataclass(frozen=True, slots=True)
class Black76Greeks:
    delta: float  # per 1.0 of forward
    gamma: float  # per 1.0 of forward
    vega: float  # per one vol point (0.01 of sigma)
    theta: float  # per calendar day, negative for a long option


def black76_greeks(
    *, forward: float, strike: float, t_years: float, sigma: float, is_call: bool
) -> Black76Greeks:
    """Greeks in the units a venue ticker reports. Only the synthetic data generator needs them."""
    _require_positive(forward, strike)
    if t_years <= 0.0 or sigma <= 0.0:
        itm = forward > strike if is_call else forward < strike
        return Black76Greeks(
            delta=(1.0 if is_call else -1.0) if itm else 0.0, gamma=0.0, vega=0.0, theta=0.0
        )
    d1, _ = _d1_d2(forward, strike, t_years, sigma)
    sqrt_t = math.sqrt(t_years)
    pdf = _norm_pdf(d1)
    return Black76Greeks(
        delta=_norm_cdf(d1) if is_call else _norm_cdf(d1) - 1.0,
        gamma=pdf / (forward * sigma * sqrt_t),
        vega=forward * pdf * sqrt_t * 0.01,
        theta=-forward * pdf * sigma / (2.0 * sqrt_t) / 365.0,
    )


class RealizedVol:
    """Annualised realized volatility of a mid price sampled on a fixed time grid.

    Keeps the first mid seen in each `sample_secs` bucket and drops any older than `lookback_secs`.
    A gap of k buckets counts as k intervals, so a feed outage lowers the sample count without
    inflating the estimate. It only ever sees what `update` was given: no look-ahead.
    """

    def __init__(self, *, sample_secs: int, lookback_secs: int) -> None:
        if sample_secs <= 0 or lookback_secs < sample_secs:
            msg = f"need 0 < sample_secs <= lookback_secs, got {sample_secs=} {lookback_secs=}"
            raise ValueError(msg)
        self._sample_secs = sample_secs
        self._sample_ns = sample_secs * 1_000_000_000
        self._max_buckets = lookback_secs // sample_secs
        self._samples: deque[tuple[int, float]] = deque()

    def update(self, ts_ns: int, mid: float) -> None:
        if not (mid > 0.0 and math.isfinite(mid)):
            return
        bucket = ts_ns // self._sample_ns
        if self._samples and bucket <= self._samples[-1][0]:
            return
        self._samples.append((bucket, mid))
        # Bound by age, not count: after an outage the pre-outage mids must not survive.
        while bucket - self._samples[0][0] > self._max_buckets:
            self._samples.popleft()

    def value(self, *, min_samples: int) -> float | None:
        """Annualised vol as a decimal (0.6 is 60%); None with fewer than `min_samples` returns."""
        samples = list(self._samples)
        if len(samples) - 1 < max(min_samples, 1):
            return None
        sum_sq = 0.0
        intervals = 0
        for (b0, m0), (b1, m1) in zip(samples, samples[1:]):
            sum_sq += math.log(m1 / m0) ** 2
            intervals += b1 - b0
        return math.sqrt(sum_sq / (intervals * self._sample_secs) * SECONDS_PER_YEAR)
