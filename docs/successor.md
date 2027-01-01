# Successor brief

This repo is archived (D24, 2027-01-02). It is being replaced by a new repo written from our own
philosophy, so that we are close to every decision instead of onboarding to a large engine.
This file is what the new repo should take from this one. It is a brief, not a plan: every item
is something this repo learned or decided, with a pointer to where the long form lives.

Nothing here is code to copy. Read it, then write the new thing small.

## 1. Why archive instead of port

- NautilusTrader 1.x is end of life upstream; 2.0 was still a release candidate (D15). Staying
  means a port of everything that touches the engine.
- Most of the engine's surface is code we do not understand and cannot see into. Several of the
  worst bugs here came from engine or adapter behaviour we had to discover, not decide (D14, D16,
  D5, no settlement at expiry). See section 4.
- What we actually own here is small: gates, the strategy FSM, one fee function, the journal,
  the run manifest. That is the part worth keeping, and it is the part we understand.

Open decision for the new repo (it reverses D1 here): which event loop, clock, order state and
matching it uses. Options are NautilusTrader 2.x used much more narrowly, or our own minimal
loop. Whichever it is, write the reason into the new repo's first decision entry.

## 2. Philosophy to keep (from `CLAUDE.md` tenets and hard rules)

Keep these as rules, each with a test that enforces it from the first commit:

- **Deterministic.** Same inputs give the same journal and report bytes.
- **One clock.** The order path reads only the simulated or venue clock, never the wall clock.
- **One strategy object across backtest, paper and live.** No mode flag in strategy or gates.
- **Fail closed.** Unknown input, NaN or an exception is a rejection, not a crash or a pass.
- **Never block the order path.** No network, thread or setup code imported by it.
- **One cost function** used by both the edge gate and the backtest fill model.
- **No look-ahead.** The strategy sees only what has been delivered to it.
- **Pessimistic execution.** Cross the spread, cap fills at displayed size, no maker fills until a
  queue model is checked against recorded fills. When two choices are defensible, take the worse.
- **Every result is deflated by its trial count.** A trial registry from day one that nothing can
  switch off (D2).
- **PnL must explain.** Attribution is not optional; a signed unexplained residual blocks adoption.
- **Guardrails are code with a test that trips them**, and a machine-checked table of them.
- **Venue containment.** Symbols, tick sizes, multipliers, fee rates and expiry hours live only in
  the venue module and config.
- **A run without its manifest is not evidence**; plumbing and synthetic runs never are.
- **Live needs explicit, multiple opt-ins**; mainnet is refused until a decision says otherwise.
- **One profile, unknown keys are errors** (D21). UTC everywhere. ASCII only. No secrets.
- **Journal vocabulary is public API.** Renames are breaking and get a decision entry.

## 3. Decisions that are about the market, not the engine

These survive the rewrite as they are. Long form in `docs/decisions.md`.

- D5: LIMIT IOC at the touch only; no maker fills in backtest.
- D10: "dry run" means do not submit, and does not default on.
- D12: on any unwind, buy back every short before selling a long, in a fixed order.
- D14: trade verticals as legs, long first, short sized to what the long filled. Revisit only if
  the new stack books combo fills onto legs.
- D17: the series is the nearest unexpired expiry, not a configured date.
- D18: entry caps count attempts, not fills.
- D19: halt on positions the FSM did not open or could not see settle.
- D20: gate order SESSION, OPERATIONAL, LIQUIDITY, EDGE, GREEK (a later stage's inputs may not
  exist when an earlier one fails).
- D22: one recorder process records one series and exits; a supervisor restarts it.
- D23: tests build a seeded synthetic market; no data fixtures committed.

## 4. Facts learned the hard way (check each again before relying on it)

From `docs/quant/execution.md` and `docs/quant/risk.md`:

- Deribit BTC options are inverse. An engine that treats them as inverse with a premium quoted in
  BTC computes PnL as qty * (1/open - 1/close): a 0.005 BTC gain showed as 33.3 BTC (D16). The
  new repo's accounting needs a round-trip PnL test on day one.
- A quote-only book can still give a resting limit a maker fill unless the fill model refuses it.
- The backtest did not settle options at expiry. Be flat before expiry; model settlement or halt.
- Expiry 08:00 UTC, settlement price is a 30-minute index TWAP, orders rejected during settlement,
  ITM options settle physically into the same-expiry daily future (as of 2026-10-28).
- Fees: 3 bps of the underlying per contract, capped at 12.5% of premium. The cap binds on the
  cheap leg. Entry fees on a typical 0DTE vertical were about 8% of the debit, the exit as much.
- Measured 0DTE median spread on 2026-10-28: 0.0035 BTC, about 8% of mark. This plus fees is the
  floor an edge must clear.
- Portfolio margin can reject the second reduce-only order of an unwind. Short first leaves a
  long as cover; the other order can leave a short you cannot close.
- Recording costs about 8 GB a day of raw stream, about a tenth after conversion.

## 5. What the new repo should not inherit

- Anything shaped by NautilusTrader's API: `node.py`, `venues/deribit.py` fill and fee models as
  written, `linearize_option`, the adapter key checks in `cli.py`.
- The recorder's stream format. Record to a format the new repo owns and documents.
- Journals from this repo. They are in this repo's vocabulary and do not need to load.

The method notes in `docs/quant/` (evaluation, execution, risk, attribution) are engine-free and
can be carried over nearly as they are, with "implemented" markers reset.

## 6. Linear

Project `nautilus-zerodte` (P-SPA-1) holds the open work. Most of it is engine-independent and
should move to the new repo's project rather than be closed: SPA-6 (first falsifiable
hypothesis), SPA-10 (risk appetite), SPA-7 (go-live criteria), SPA-13 (history data provider),
SPA-15 (evaluation harness), SPA-16 (attribution), SPA-17 (continuous recording), SPA-18 and
SPA-11 (kill switch; SPA-11 assumes combo-first flatten, which D14 reversed), SPA-20.
