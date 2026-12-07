# Execution: fills, costs and settlement

What a backtest fill is in this repo, what the venue charges, and what is not modelled.

**Not implemented:** latency, slippage, walking the book, a participation cap, maker fills,
settlement at expiry, pin risk, and any cost-stress tooling.

## 1. What the backtest actually does

- **Data.** Quotes for the underlying and the options, venue greeks for the options. The book is
  top of book only (`L1_MBP`), built from quotes. No trades, no depth.
- **Instrument fix.** The adapter marks BTC options inverse. The engine then computes PnL as
  `qty * (1/open - 1/close)`: buying one contract at 0.0100 and selling at 0.0150, a gain of
  0.005 BTC, shows as 33.3 BTC. `venues/deribit.linearize_option` clears the flag when a backtest
  loads the instruments. Catalogs keep the flag as recorded. A live node is not fixed.
- **Venue.** NETTING, MARGIN, no base currency, a balance in the settlement currency (`1 BTC` in
  the profile). HEDGING, CASH or a USD balance each break the accounting for these instruments.
- **Orders.** The strategy sends LIMIT IOC only, priced at the touch of the last chain snapshot:
  the ask to buy, the bid to sell. An IOC that does not fill is cancelled; nothing rests.
- **Size.** A fill takes at most the displayed size (`liquidity_consumption`). The LIQUIDITY gate
  also rejects an entry when either leg shows less than the order quantity.
- **No maker fills.** `NoMakerFillModel` hands the engine an empty book for a resting order.
  `prob_fill_on_limit=0.0` alone does not do that on a quote-only book.
- **No latency and no slippage.** No latency model is configured and `prob_slippage` is 0: an
  order is matched at the timestamp of the decision, against the book the decision read. That is
  optimistic. The "one tick worse" stress in section 5 stands in for it.
- **Fees.** `CappedOptionFeeModel`: the flat fee per contract from the instrument (`taker_fee`),
  capped at `fees.option_premium_cap_rate` of the premium, times quantity and multiplier. The
  edge gate calls the same function (`costs.capped_fee_per_contract`) on the prices it would
  cross, and assumes the exit costs the entry's fees again. An option not quoted and settled in
  its underlying raises: linear USDC options are unsupported.
- **No settlement at expiry.** At the expiry timestamp the engine logs `No underlying instrument
  for option ...` and leaves the position open. The run is marked not evidence, and a strategy
  that reaches the roll with a round trip unfinished journals `EXPIRED_OPEN` and stops entering.
  The defence is the forced flatten `exits.flatten_minutes_before_expiry` (30) before expiry.

### What "edge" is

Per contract, in the premium's currency:

```
edge = fair_debit - exec_debit - 2 * entry_fees - exit_half_spread
```

`fair_debit` is Black-76 at the realized-volatility forecast, long strike minus short strike,
divided by the forward when the premium is quoted in the underlying. `exec_debit` is the long
ask minus the short bid. `exit_half_spread` is half of both legs' spreads. The EDGE gate compares
`edge / exec_debit` in bps with `gates.min_edge_after_cost_bps`. The forecast is plain realized
volatility times `vol.forecast_scale`. No run has shown that it predicts anything.

### How large the fees are

Fees are per contract and linear in quantity, so their share of the debit does not depend on
order size. Worked from the schedule in section 2, where 3 bps of one BTC is a flat fee of 0.0003
BTC per contract: buy a call at 0.0054 and sell one at 0.0006, a debit of 0.0048. The long leg pays
`min(0.0003, 0.125 * 0.0054) = 0.0003` and the short leg `min(0.0003, 0.125 * 0.0006) = 0.000075`.
Entry fees are 0.000375, 7.8% of the debit, and the exit pays about the same again. The cap binds
on the cheap leg, which pays 12.5% of its premium each way.

## 2. Venue facts that bear on cost and settlement

Deribit BTC options as of 2026-10-28, taken from the owner's state assessment of that date
(not in git). Nothing in the code checks them. Check again before relying on one.

- **Fees since 2026-08-01.** Options: 3 bps of the underlying per contract, maker and taker,
  capped at 12.5% of premium. Perpetuals and futures: 1.5 bps maker, 3.5 bps taker. A combo order
  pays no fee on its cheaper direction; we trade legs, so both legs pay. Daily options pay no
  delivery fee.
- **Expiry.** 08:00 UTC, four daily expiries listed. The expiry price is a 30-minute TWAP of the
  index into 08:00, not the last quote.
- **Settlement pause.** At 08:00 UTC the venue rejects orders with `settlement_in_progress`.
- **Physical settlement.** Since 2026-08-01 an in-the-money inverse option settles into the
  same-expiry daily future at the strike, which then cash-settles. A position held through
  expiry becomes a futures position. Nothing here models that; be flat before 08:00.
- **Measured spread.** On 2026-10-28 the 0DTE expiry's median two-sided spread was 0.0035 BTC,
  about 8% of mark, with 32 of 54 strikes quoted. The profile's `max_leg_spread_pct` is 0.25.
- **Cost floor.** Crossing that spread on entry and exit plus up to 12.5% of premium per leg in
  fees is what an edge has to clear before it is an edge.

## 3. Rules for changing the fill or cost model (T7, T9)

1. Cross the spread. No mid-price fills.
2. Cap at displayed size. A larger request is a partial fill, not a bigger fill at the touch.
3. No maker fills without a queue-position and adverse-selection model checked against recorded
   fills.
4. One cost function for the gate and the venue. Two sets of constants is a defect.
5. Fee rates come from the instrument and the profile, never from a constant in core code.
6. When two modelling choices are defensible, take the worse one.

## 4. Units

Premium is in BTC per contract, strikes and the forward are in USD, settlement is in BTC.

- `strategy.premium_in_underlying` decides from the instrument whether fair value is divided by
  the forward. A premium not in its settlement currency is refused, because the risk caps are
  settlement-currency amounts.
- Contract multiplier, tick size and minimum quantity come from the instrument.
- Any conversion between BTC and USD must name the price and its timestamp. A BTC PnL valued in
  USD has a cross term (`docs/quant/attribution.md`).

## 5. Stress defaults (not implemented)

| Knob | Stressed value |
| --- | --- |
| Fees | 2x |
| Fill price | One tick worse |
| Displayed size | Halved |

An edge that does not survive all three at once was in the cost model, not in the market.
