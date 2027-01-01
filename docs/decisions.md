# Decision log

Decisions a later session must not silently undo: the decision, the reason, what would reverse
it. D1 to D13 date from 2026-09; D14 on were made by the reset and recorded 2026-12-04; there was
never a D8. Superseded by the reset: D7 (doc tiers), D11 and D13 (combo close and the hand-kept
exposure record; see D14). Bind no code today: D3, D4 (attribution) and D6 (shock grid, margin);
their method is in `docs/quant/`. The full text of all of these is in git history.

## Kept from before the reset

**D1 - Extend NautilusTrader, do not vendor or rewrite it.** We own gates, the strategy FSM, the
fee function, the journal and the run manifest. Why: engine code is unbounded work where a
mistake costs money. Reverse when: tracking upstream costs more than owning the equivalent code.

**D2 - A registered trial count, not a one-shot holdout.** Every backtest appends to
`runs/trials.jsonl`; nothing switches that off and nothing reads it yet. Why: what corrupts
inference is losing count of how often you looked. Reverse when: trials keep happening outside it.

**D5 - LIMIT IOC only, and no maker fills in backtest (amended by the reset).** The strategy
sends only LIMIT IOC orders at the touch. The backtest venue caps a fill at displayed size and
gives a resting order an empty book, because `prob_fill_on_limit=0.0` alone does not stop one
filling on a quote-only book. Why: a passive fill assumes front of queue and no adverse
selection. Reverse when: a queue-position model exists and is checked against recorded fills.

**D9 - Run artifacts go under `ZERODTE_RUNS_DIR`, default `runs/`.** `tests/conftest.py` points
it at a tmp dir per test and fails any test that changes the real `runs/`. Why: the suite once
appended to the operator's own journal. Reverse when: test records can be told from real ones.

**D10 - `dry_run` means "do not submit" and does not default on.** `paper` is OBSERVE, with no
execution client, unless `--live`, `allow_live: true` and `ZERODTE_ALLOW_LIVE=1` are all present;
`--live` with one missing, or on mainnet, refuses the run. `--build-only` replaced `--dry-run`.
Why: defaulting `dry_run` on makes every backtest trade nothing and look like "no edge". Reverse
when: the env var sits exported in a shell; then confirm the notional interactively.

**D12 - Short leg first on any unwind, in a fixed order.** `_work_exit` buys back every short
before selling a long and picks by instrument id, never by set order. Why: the other order
leaves a naked short call at 0DTE. Reverse when: a structure's short cannot be closed first; then
a per-structure order with its own test, never an arbitrary one.

## Made by the reset

**D14 - Legs, not combos.** The vertical is two leg orders, long first; the short is sized to
what the long filled, and a mismatch is unwound. Why (from the 2026-10-28 assessment, not
re-checked on 1.231.0): the engine creates no position for a spread fill and the adapter does
not synthesise leg fills (upstream #4329). Cost: leg risk between the two orders, no combo fee
discount. Reverse when: upstream books combo fills on the legs.

**D15 - Stay on NautilusTrader 1.231.0 for now.** Why: 2.0 has no final release (rc10,
2026-11-30) and the code runs on 1.231.0. Cost: 1.x is end of life and gets no more fixes.
Reverse when: 2.0 is released, or a fix we need exists only in 2.x. Then port.

**D16 - Rewrite `is_inverse` when a backtest loads instruments.** The adapter marks BTC options
inverse and the engine then computes PnL as qty * (1/open - 1/close): a 0.005 BTC gain on one
contract shows as 33.3 BTC. `linearize_option` clears the flag at load, so catalogs keep what the
venue sent. Live nodes are not fixed. Reverse when: the adapter or the engine gets it right.

**D17 - The series is the nearest unexpired expiry in the cache, not a configured date.** Why: a
configured date is wrong the next day, and the expiry hour is venue knowledge (hard rule 1). With
nothing listed the strategy journals `NO_SERIES`. Reverse when: a strategy needs another series.

**D18 - Entries are counted per attempt.** `max_entries_per_session` counts intents that passed
the gates, filled or not, dry run included. Why: the cap then bounds orders sent, and an entry
that keeps missing cannot fire every second all day. Reverse when: missed entries are shown to
waste sessions; then cap attempts and fills separately.

**D19 - Halt on positions the FSM does not manage.** Positions open at start
(`OPEN_POSITIONS_AT_START`) or a round trip unfinished at expiry (`EXPIRED_OPEN`) stop all new
entries; only a restart with no open positions clears it. Why: the FSM starts FLAT and cannot
adopt legs or see settlement. Reverse when: it can rebuild a round trip from the cache.

**D20 - Gate order and journal vocabulary changed (breaking, hard rule 8).** Order is SESSION,
OPERATIONAL, LIQUIDITY, EDGE, GREEK; it was EDGE, LIQUIDITY, REGIME, SESSION, OPERATIONAL, GREEK.
Why: a later stage's inputs may not exist when an earlier one fails. Dropped: stages REGIME and
LEARNING, state `PendingApproval`, rules `min_liquidity_score`, `trading_state_inactive`,
`feed_unhealthy`. Added rules: `max_leg_spread_pct`, `min_displayed_size`, `greeks_unknown`,
`leg_data_unavailable`, `vol_forecast_unavailable`, `max_entries_per_session`,
`max_premium_at_risk`. Journals from before the reset do not load.

**D21 - One profile, no layering.** `configs/btc.yaml` is the whole config and unknown keys are
errors. Why: nine merge layers hid what a run used, and a typo fell back to a default. Reverse
when: a second profile exists and copying it is shown to cause drift.

**D22 - The recorder records one series and exits.** A supervisor starts the next. Why: rolling
inside the process leaks the old series' file handles, and one stream per expiry is the unit
`convert` takes. Reverse when: the stream writer closes files on unsubscribe.

**D23 - Tests build the synthetic catalog; no data fixtures are committed.** Why: the generator
is seeded, byte-identical and reviewable as code, and it builds instruments as the adapter
defines them, so the D16 fix runs in every test. Reverse when: a recorded slice is needed as a
regression fixture; commit it small and say what it is.

## Archive

**D24 - Archive this repo and build a successor from our own philosophy (2027-01-02).** No
further work lands here. Why: NautilusTrader 1.x is end of life and nearly everything would need
a port (D15), and staying means onboarding to a large engine whose behaviour we keep discovering
rather than deciding (D14, D16, D5, no settlement at expiry). The part we own and understand is
small. The successor keeps the tenets and the market-facing decisions and reopens D1 (which
engine, if any); `docs/successor.md` lists what carries over. Reverse when: the successor is
abandoned before it reaches this repo's loop (record, convert, backtest, observe).
