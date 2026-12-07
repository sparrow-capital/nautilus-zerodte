# Risk and guardrails

Loss limiting is a feature with acceptance criteria, not a hope. Read this before touching the
limits in `configs/btc.yaml`, `gates.py`, the exit path in `strategy.py`, or anything else that
limits loss.

## 1. Guardrails (T12)

Every row needs a test that **trips** it. A limit with no test does not exist.
`tests/test_guardrail_registry.py` parses this table and fails if a row names a trip test that is
not in the suite, so the only way off NOT IMPLEMENTED is to name a test that is really there. It
cannot tell whether the named test really trips the guardrail.

| Guardrail | Enforced where | The test must show | Trip test |
| --- | --- | --- | --- |
| Unknown gate input rejects (T5) | `gates.py`, every stage | None in any input rejects at its own stage | `tests/test_gates.py::test_unknown_input_rejects` |
| A gate that cannot run rejects (T5) | `gates.py`, `evaluate_gates` | An exception while evaluating returns a rejection and does not raise | `tests/test_gates.py::test_exception_during_evaluation_is_a_rejection_not_a_raise` |
| NaN gate input rejects (T5) | `gates.py`, every comparison written as "not in the healthy range" | NaN in any numeric input rejects at its own stage | `tests/test_gates.py::test_nan_input_rejects` |
| Session window | `gates.py`, SESSION | An entry just outside the hours-to-expiry window is rejected | `tests/test_gates.py::test_session_window_passes_at_its_bounds_and_rejects_just_outside` |
| Max entries per session | `gates.py`, SESSION, on the attempts `strategy.py` counts | The entry after the cap is rejected | `tests/test_gates.py::test_max_entries_per_session_stops_the_next_entry` |
| Data staleness halt | `gates.py`, OPERATIONAL | An underlying quote or chain snapshot past the age limit, or stamped in the future, rejects | `tests/test_gates.py::test_stale_data_rejects_just_past_the_age_limit` |
| Daily loss entry stop | `gates.py`, OPERATIONAL, on the session PnL `strategy.py` keeps in memory | No new entry once the session is down `max_daily_loss` | `tests/test_gates.py::test_daily_loss_budget_stops_new_entries_at_the_limit`, `tests/test_strategy_backtest.py::test_max_daily_loss_stops_new_entries_after_a_loss` |
| Daily loss limit that survives a restart, then flat and halt | NOT IMPLEMENTED - session PnL is in memory and a restart zeroes it | Trading stays stopped for the session after a restart | NOT IMPLEMENTED |
| Net greek caps (delta, gamma, vega) | `gates.py`, GREEK | An intent that would breach is rejected, on either side | `tests/test_gates.py::test_net_greek_beyond_its_cap_rejects_on_either_side` |
| Premium-at-risk cap per entry | `gates.py`, GREEK | A long-leg premium above the cap, or not above zero, is rejected | `tests/test_gates.py::test_premium_at_risk_above_the_cap_rejects` |
| Per-trade stop loss | `strategy.py`, `exit_signal` | A losing path exits at the cap | `tests/test_strategy_backtest.py::test_stop_loss_exits_the_position` |
| Forced flatten before expiry | `strategy.py`, flatten time alert | An open position is unwound at the alert and nothing new is opened after it. Not a guarantee of flat: a leg with nothing quoted on the side the exit takes blocks the unwind | `tests/test_strategy_backtest.py::test_forced_flatten_before_expiry_buys_back_the_short_leg_first`, `tests/test_strategy_backtest.py::test_no_entries_after_the_flatten_alert_even_when_the_session_gate_would_allow_them` |
| Short leg closed first on unwind | `strategy.py`, `_work_exit` | No step of an unwind leaves a naked short; a short that cannot be bought back keeps its long | `tests/test_strategy_backtest.py::test_exit_buys_back_the_short_leg_before_selling_the_long`, `tests/test_strategy_backtest.py::test_one_sided_short_leg_blocks_the_exit_and_the_long_is_never_sold_first` |
| Strategy fails closed (T5) | `strategy.py` | Missing greeks, a stale leg quote or an error while evaluating produces no order | `tests/test_strategy_backtest.py::test_fail_closed_missing_greeks_on_a_leg`, `tests/test_strategy_backtest.py::test_fail_closed_stale_leg_quote`, `tests/test_strategy_backtest.py::test_fail_closed_exception_in_evaluation_is_a_rejection_not_a_crash` |
| Halt on positions open at start | `strategy.py`, `on_start` | A strategy that starts with open positions journals `OPEN_POSITIONS_AT_START` and rejects every entry with `unmanaged_positions` | `tests/test_strategy_backtest.py::test_open_positions_at_start_are_journalled_and_nothing_is_opened` |
| Halt on an unsettled expiry | `strategy.py`, `_on_roll` | A series that expires with a round trip unfinished journals `EXPIRED_OPEN` and rejects every later entry with `expired_open` | `tests/test_strategy_backtest.py::test_round_trip_open_at_expiry_journals_expired_open_and_stands_down` |
| Config rejects unknown keys | `config.py`, every section | A typo in a limit is an error, not a silent default | `tests/test_config.py::test_unknown_nested_key_is_an_error` |
| Negative edge gate requires `plumbing: true` (hard rule 4) | `config.py`, `AppConfig` | A profile with `min_edge_after_cost_bps` below zero does not load unless it says it is plumbing | `tests/test_config.py::test_negative_edge_gate_requires_plumbing_true` |
| Committed profile is not live | `configs/*.yaml` | Every profile has `allow_live` false and `live.testnet` true | `tests/test_config.py::test_no_committed_profile_allows_live`, `tests/test_config.py::test_no_committed_profile_points_at_mainnet` |
| Live orders need three opt-ins | `cli.py` | Missing the env var or the profile opt-in refuses the run; without `--live` nothing is submitted | `tests/test_cli.py::test_live_refused_without_the_env_var`, `tests/test_cli.py::test_live_refused_without_profile_allow_live`, `tests/test_cli.py::test_profile_and_env_var_without_the_flag_do_not_go_live` |
| Mainnet live is refused | `cli.py` | `--live` against a profile with `live.testnet` false refuses, even with all three opt-ins | `tests/test_cli.py::test_mainnet_live_refused_even_with_all_three_opt_ins` |
| No maker fills in backtest (T9) | `venues/deribit.py`, `NoMakerFillModel` | A resting limit the market trades through does not fill | `tests/test_node_backtest.py::test_guardrail_resting_limit_never_fills_as_maker` |
| Fills capped at displayed size (T9) | `venues/deribit.py`, venue config | Two orders against one displayed size cannot both fill in full | `tests/test_node_backtest.py::test_guardrail_ioc_fills_cannot_take_more_than_the_displayed_size` |
| Inverse-option accounting | `venues/deribit.py`, `linearize_option` | Round-trip PnL is the premium difference times quantity, less fees | `tests/test_node_backtest.py::test_guardrail_round_trip_pnl_is_premium_difference_times_quantity_less_fees` |
| Fee cap, identical in gate and venue (T7) | `costs.py`, used by the venue fee model | The venue charges what the gate predicted | `tests/test_venue_deribit.py::test_fee_model_charges_what_the_shared_cost_function_predicts` |
| Order path isolation (T6) | Source scan | An order-path module importing setup, network or pool code fails the suite | `tests/test_tenets.py::test_order_path_does_not_import_setup_io_or_concurrency` |
| One clock (T3) | Source scan | An order-path module reading the wall clock fails the suite | `tests/test_tenets.py::test_order_path_reads_no_clock_but_the_engines` |
| Consecutive-loss circuit breaker | NOT IMPLEMENTED | Breaker trips and requires manual reset | NOT IMPLEMENTED |
| Margin utilisation ceiling | NOT IMPLEMENTED | Halt above threshold, with headroom for a half-finished unwind | NOT IMPLEMENTED |
| Reconciliation mismatch halt | NOT IMPLEMENTED | Mismatch halts and journals; never auto-corrects | NOT IMPLEMENTED |
| Max orders and notional per minute | NOT IMPLEMENTED - the NautilusTrader risk engine runs at its defaults | Rate breach rejects and journals | NOT IMPLEMENTED |
| Operator kill switch | NOT IMPLEMENTED | An operator action flattens and halts | NOT IMPLEMENTED |

**Guardrails fail closed and never auto-reset.** The two halts stay set until the process is
restarted with no open positions, so resuming is a human action. A breaker that clears itself is
a delay, not a control.

## 2. What the limits do and do not bound

The loss controls are the gates (`gates.py`) before an entry and the exit path in `strategy.py`.
There is no separate risk process, and nothing watches the account from outside the strategy.

- **Premium at risk is the long leg's premium, not the debit.** A completed debit call vertical
  can lose at most the debit paid, but the legs are two orders, long first. If the short never
  fills, the long is sold back; if it cannot be sold it expires and the loss is its whole
  premium. `max_premium_at_risk` caps that worst case per entry.
- **The entry cap counts attempts.** `max_entries_per_session` bounds entries tried per series,
  filled or not. A session is one series, from its selection to the roll after expiry.
- **The daily loss limit only stops entries.** It compares realized PnL of closed round trips
  with `max_daily_loss`. It does not close an open position, does not see unrealized loss, and
  is forgotten on restart.
- **The greek caps are a snapshot at entry.** They compare the venue's greeks for the open
  position plus the intent with the caps, once, when the intent is evaluated. No shock is
  applied and an open position is not re-checked as spot moves.
- **Exits need a quote on the side they take.** The stop, the take profit and the forced flatten
  buy back the short at its ask and then sell the long at its bid. While either of those is
  missing or stale the stop and the take profit cannot trigger; the flatten alert still does. A
  leg with nothing on its side blocks the unwind (`EXIT_BLOCKED`), which is retried on every
  chain snapshot. The order is fixed, so a blocked short keeps its long and no step leaves a
  naked short.
- **Expiry with a position open is a halt, not a recovery.** The venue settles what is left and
  the strategy cannot see that settlement. It journals `EXPIRED_OPEN`, drops the round trip
  without a PnL entry, and opens nothing until restarted.
- **A restart does not adopt positions.** The strategy starts flat. If the cache shows positions
  it journals `OPEN_POSITIONS_AT_START` and opens nothing; those positions get no stop and no
  flatten from it, and closing them is done by hand at the venue.

**What does not exist, stated plainly.** There is no operator kill switch: no command, file or
signal flattens. Stopping the node (SIGINT or SIGTERM) submits no orders; it journals how many
positions are open and exits with them still on. There is no consecutive-loss breaker, no margin
check of any kind, no halt on a reconciliation mismatch, and no order-rate or notional limit
beyond NautilusTrader's defaults. There is no hedge: the strategy trades the two option legs and
nothing else. Sections 3 to 5 describe controls that are not built.

## 3. The shock grid (not implemented)

The greek caps bound exposure to a small move only. The one structure traded today is a debit
vertical: with both legs on it cannot lose more than its debit, whatever the move, which is why
none of this is built. A structure that can lose more than it paid is fine until the jump, and
needs a stress test next to the caps:

1. **Calibrate to trailing realised volatility**, at plus and minus one, two and three sigma. A
   one percent spot shock is not a shock for BTC: daily realised volatility is several times
   that, and hourly moves of five to fifteen percent have happened repeatedly.
2. **Add a fixed catastrophic scenario** that does not depend on recent calm. A grid that
   shrinks when the market is quiet disappears exactly when it is most needed.
3. **Make it two-dimensional and do not assume a sign.** The equity reflex "spot down, vol up"
   is unreliable in crypto: BTC skew flips to calls-bid in bull phases. Shock spot and vol
   jointly and report the worst cell, not the diagonal.

The number that decides whether a strategy can be traded at all is the loss in the worst cell
against account equity.

## 4. Margin and liquidation (not implemented)

Nothing simulates or checks margin. The backtest account is a NautilusTrader margin account
because that is what accounts correctly for these instruments, not because it models the
venue's requirement. The hazards apply to any position with a short leg, the vertical's short
call included:

- On coin-settled products **the collateral is the coin whose price moves with the position**. A
  spot move can raise the requirement and cut the value of what is posted against it at the
  same time, so a book can be right about direction and still be liquidated.
- A margin guardrail has to use the venue's own formula, measure utilisation under the shock
  grid and not only at spot, halt well below the liquidation point, and treat liquidation as a
  worst-case fill, not a mid-price unwind.
- **Portfolio margin can wedge a sequential unwind.** Closing one leg of a hedged pair can raise
  the requirement on what remains, and Deribit's position-management guidance says the next
  reduce-only order can then be rejected with "Not Enough Funds". The unwind here buys the short
  back first, so what remains is a long option whose loss is bounded by its premium, and a
  buy-back that is refused leaves the long on as cover. The other order could leave a short that
  cannot be closed. None of this has been tried against the venue, and it is the first thing a
  testnet run should try to break.

## 5. Sizing and reporting (not implemented)

`structure.order_qty` is a constant from the profile; there is no sizing logic. When there is:
size from the **stressed** loss, not the expected one; state and cap any Kelly fraction
independently, because the tails are fat and estimated from short history; and never fit sizing
in the sweep that chose the strategy.

`backtest` prints fills, positions, win rate, realized PnL, commissions and the balance change.
It reports no drawdown, CVaR, worst trade or loss distribution. A report that does should lead
with risk, in this order: maximum drawdown and time to recovery, CVaR at 95 and 99, worst trade
and worst day, the shape of the loss distribution, the worst cell of the shock grid, margin
utilisation. Return comes after all of that, because that is the order in which they kill you.
