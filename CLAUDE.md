# CLAUDE.md - nautilus-zerodte

**This repo is archived (D24, 2027-01-02). Do not add features or fixes here.** Read it for
reference only; new work goes in the successor repo. `docs/successor.md` says what to carry over.

A thin extension of NautilusTrader 1.231.0 (pinned): one 0DTE strategy on Deribit BTC options, a
backtest runner, a recorder and an observe-only paper mode. `README.md` says what exists and what
does not. This file is loaded on every turn and holds rules only.

## Prime directive

NautilusTrader owns the event loop, message bus, clock, order and position state, matching, the
catalog and venue connectivity. We own the gates, the strategy FSM, the fee function, the journal
and the run manifest. If something is missing upstream: config it, subclass it, and only then
wrap it here. **If you are writing a scheduler, a queue, or a clock, stop.**
`.cursor/rules/ponytail.mdc` governs how much code you write; this file wins where they conflict.

## Tenets, and where each is enforced today (tests are in `tests/`)

- **T1 Extend, do not fork the engine.** Not enforced; a wrapper names what it stands in for.
- **T2 Deterministic, and robust beyond determinism.** Same inputs, same catalog and journal
  bytes: `test_synthetic.py`, `test_strategy_backtest.py`. Bootstrap resampling: not enforced.
- **T3 One clock.** `test_tenets.py` scans the order path (`strategy`, `gates`, `pricing`, `costs`,
  `journal`) for wall-clock reads. `cli.py` and `node.py` read it only to stamp run directories.
- **T4 One strategy object across backtest, paper and live.** `test_tenets.py`: no mode flag in
  `strategy.py` or `gates.py`. `dry_run` means "do not submit" in every mode.
- **T5 Fail closed.** Unknown input, NaN or an exception rejects: `test_gates.py`, and the
  `test_fail_closed_*` cases in `test_strategy_backtest.py`.
- **T6 Never block the order path.** `test_tenets.py` scans its imports: no setup, network,
  thread or pool code. Imports only: the journal still flushes to disk on the engine thread.
- **T7 Costs are identical everywhere.** One fee function (`costs.py`) for the edge gate and the
  backtest venue: `test_venue_deribit.py`. The realized-on-predicted edge regression: not built.
- **T8 No look-ahead.** Not enforced by a test. The strategy reads only what the engine delivered.
- **T9 Pessimistic execution.** LIMIT IOC at the touch, fills capped at displayed size, no maker
  fills: `venues/deribit.py`, `test_guardrail_*` in `test_node_backtest.py`.
- **T10 Every result is deflated by its trial count.** Not enforced; only the registry
  (`runs/trials.jsonl`) exists.
- **T11 PnL must explain.** Not enforced; no attribution code exists.
- **T12 Guardrails are code, each with a test that trips it.** `test_guardrail_registry.py` fails
  when a row of the table in `docs/quant/risk.md` names a test that does not exist.

## Hard rules

1. **Venue containment.** Venue knowledge lives only in `src/nautilus_zerodte/venues/`,
   `synthetic.py` and `configs/`. No hardcoded symbol, tick size, multiplier, settlement currency,
   expiry hour or fee rate anywhere else. (`test_tenets.py` scans string literals and imports.)
2. **Every change lands with its tests, same pass.** A bug fix gets a test that fails on the
   unfixed code: revert the fix, watch it go red, restore.
3. **A run without its manifest is not evidence.** `backtest` writes one; `paper` does not.
4. **Plumbing runs are never evidence.** A negative `min_edge_after_cost_bps` does not load
   without `plumbing: true`. `backtest` marks a plumbing profile, a synthetic catalog, an open
   position at the end or a dirty tree `evidence: false`. No other relaxed gate is detected.
5. **Live submission needs three opt-ins:** the `--live` flag, `allow_live: true` in the profile
   and `ZERODTE_ALLOW_LIVE=1`. `--live` with either of the others missing is refused (exit 2),
   never downgraded, and `--live` with `live.testnet: false` is refused outright. Without
   `--live`, `paper` is OBSERVE and builds no execution client. `dry_run` does not default on (D10).
6. **No secrets in the repo.** Keys are never logged or journalled, not even partly masked.
7. **UTC everywhere in code.**
8. **Journal event names, gate stages, rule names, FSM states and transition reasons are public
   API.** A rename is a breaking change and gets an entry in `docs/decisions.md`.
9. **ASCII only in anything checked in** (`test_tenets.py`). No emoji.
10. **No new dependency without a written reason next to it.**

## Routing

Under `docs/`: `quant/evaluation.md` before comparing runs or tuning a number; `quant/execution.md`
for fills, fees, settlement and venue facts; `quant/risk.md` for limits and the guardrail table;
`quant/attribution.md` for PnL explain (not built); `decisions.md` for why something is as it is.

## Commands and modules

```bash
make setup    # uv sync --locked --group dev (Python 3.14, uv)
make lint     # ruff check and ruff format --check
make test     # pytest
make demo     # synth, then backtest on the synthetic catalog
uv run nautilus-zerodte backtest --config configs/btc.yaml --catalog <catalog dir>
uv run nautilus-zerodte journal --path <run dir>/journal.jsonl
uv run nautilus-zerodte record --config configs/btc.yaml    # network: mainnet public data
uv run nautilus-zerodte paper --config configs/btc.yaml     # network: OBSERVE, no orders
```

`configs/btc.yaml` is the one profile; unknown keys are errors. Under `src/nautilus_zerodte/`:
`config.py` schema, `gates.py` pure gates, `pricing.py` Black-76 and realized vol, `costs.py` fee
function, `journal.py` JSONL audit trail, `strategy.py` the strategy and its FSM, `node.py`
backtest runner and manifest, `recorder.py` record and convert, `synthetic.py` synthetic catalog,
`cli.py` commands and the live gate, `venues/` Deribit backtest venue and live clients.

## Style

Plain words, no hype. "fixes", not "remediations". Comments say why, not what. A `ponytail:`
comment marks a deliberate shortcut and names its ceiling and upgrade path. Small diffs, deletion
over addition, boring over clever. Docs state what the code does today; a plan is not a fact.
