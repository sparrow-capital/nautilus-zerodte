# PnL attribution

**Not implemented.** No attribution code exists; the learning module was deleted in the reset.
This file keeps the method so the next attempt starts from it. **What exists:** each closed
round trip writes one `PNL` journal line with `realized_pnl`, `commissions`, `entry_debit`,
`qty`, `exit_reason`, `edge_predicted_bps` and `edge_realized_bps`. A recorded catalog holds the
option quotes and the venue's greeks (delta, gamma, vega, theta, mark IV, forward) at each
update. Vanna, volga and charm would have to be computed.

## The decomposition

Realized PnL is a **path sum**, not a two-endpoint expansion: for each interval `i` between
snapshots, with greeks sampled at the start of the interval, summed from entry to exit. For 0DTE
gamma changes by orders of magnitude within a holding period, so greeks frozen at the fill
measure a different quantity.

| Term | Per interval |
| --- | --- |
| delta | `delta_i * dS_i` (the vertical is not hedged, so this is often the largest term) |
| gamma | `0.5 * gamma_i * dS_i^2` |
| theta | `theta_i * dt_i` |
| vega | `vega_i * dIV_i`, with each leg's own IV |
| vanna, volga | `vanna_i * dS_i * dIV_i`, `0.5 * volga_i * dIV_i^2` |
| charm | `charm_i * dS_i * dt_i` |
| commission | from the fills |
| slippage | `(fill_px - mid_at_submit) * signed_qty` |

`residual = realized_pnl - sum(terms)`.

**The inverse-contract term.** PnL is in BTC while risk is judged in USD. A PnL of `P` BTC is
worth `P * S` USD, so `d(usd_pnl) = S * d(btc_pnl) + btc_pnl * dS`. The second term is extra
delta that is not in the option's own delta and is signed with the position. A USD decomposition
that omits it shows a signed residual on trending days.

## The two tests that would gate adoption

1. **Signed residual (T11).** Test whether the mean residual across trades differs from zero,
   using the effective sample size, not the raw trade count. A mean significantly different from
   zero blocks adoption: it is a modelling error with a direction. A large zero-mean residual is
   discretisation noise and does not block.
2. **Cost reconciliation (T7).** Fit `edge_realized_bps = a + b * edge_predicted_bps + e`.
   Require `a` near zero and `b` near one. A slope well below one is a scale error in the cost
   model that can cancel on average and still fail on the trades the strategy selects.

## Non-goals

- No fitted model until the rule-based decomposition closes. A model fitted on a wrong cost
  model learns the cost model.
- No implied-volatility surface. Use the venue's per-leg IV and its timestamp; a stale one is a
  rejection (T5), not a reason to build a surface.
