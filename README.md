# nautilus-zerodte

**Archived 2027-01-02.** No further work lands here. The code is dated against NautilusTrader
(1.x is end of life) and is being replaced by a new repo built from our own philosophy, so that
we stay close to every decision instead of onboarding to a large engine. What carries over is in
`docs/successor.md`; why is D24 in `docs/decisions.md`. Everything below describes the repo as
it was left.

A small extension of [NautilusTrader](https://github.com/nautechsystems/nautilus_trader) 1.231.0
for researching 0DTE options on Deribit. It has one strategy (a debit call vertical on the nearest
BTC expiry, a naive baseline with no demonstrated edge), a backtest runner that says whether a run
may be cited, a recorder for public market data, and a paper mode that observes and sends nothing.
It has never submitted a live order.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and Python 3.14.

```bash
make setup                                                    # uv sync --locked --group dev
uv run nautilus-zerodte synth --out data/catalogs/synthetic   # deterministic synthetic market
uv run nautilus-zerodte backtest --config configs/btc.yaml --catalog data/catalogs/synthetic
```

`make demo` runs the last two. `backtest` prints a summary and the gate report, and writes
`journal.jsonl`, `summary.json` and `manifest.json` into `runs/<UTC stamp>-backtest/`. The first
line of the summary says whether the run is evidence; on the synthetic catalog it never is. The
gate report counts every evaluation and the stage and rule of every rejection.
`uv run nautilus-zerodte journal --path <run dir>/journal.jsonl` prints it again.

## The loop

```bash
uv run nautilus-zerodte record --config configs/btc.yaml
uv run nautilus-zerodte convert --stream data/streams/<stamp>/stream --catalog data/catalogs/<day>
uv run nautilus-zerodte backtest --config configs/btc.yaml --catalog data/catalogs/<day>
```

1. `record` needs no keys and builds no execution client. It reads Deribit mainnet public data,
   whatever `live.testnet` says, and records quotes and greeks for every option of the nearest
   unexpired expiry plus quotes for `market.underlying_id`. One process records one series: it
   exits `recorder.exit_delay_secs` after that expiry, so restart it from cron, launchd or a shell
   loop. `--duration-secs` stops it earlier. It prints the `convert` command when it stops.
2. `convert` writes a new Parquet catalog and refuses a directory that is not empty. Measured:
   5 to 6 MB of feather a minute (about 8 GB a day), about a tenth of that after convert. Check
   the catalog, then delete the stream.
3. `backtest`, then read the gate report: the rule with the most rejections is the number that
   binds. Change one number in `configs/btc.yaml`, commit it, rerun.

Every backtest appends one line to `runs/trials.jsonl`. There is no switch that turns this off.

## Paper

```bash
uv run nautilus-zerodte paper --config configs/btc.yaml    # OBSERVE, until Ctrl+C
```

OBSERVE is the default: gates evaluate on mainnet public market data (the same books `record`
sees, whatever `live.testnet` says), intents are journalled, and no execution client is built.
Nothing is filled, so there is no PnL. `--build-only` constructs the node and exits;
`--duration-secs` bounds the run. `--live` needs the flag, `allow_live: true` in the profile and
`ZERODTE_ALLOW_LIVE=1`, sends orders to testnet, and is refused outright when `live.testnet` is
false. `record` and OBSERVE refuse to start when the adapter's own `DERIBIT_API_KEY` or
`DERIBIT_API_SECRET` is set, because the adapter would authenticate with them unasked.

## Evidence

A result may be cited only with its manifest: `manifest.json` holds the profile and its hash, the
git SHA and dirty flag, the catalog hash, the data range, the fill-model seed and the versions.
`summary.json` says `evidence: false`, with the reasons, when the profile is marked
`plumbing: true` (the schema demands it for a negative edge gate), the catalog is synthetic, a
position is still open at the end, or the git tree is dirty or has no commit. `evidence: true`
means only that none of these applies. It says nothing about sample size or how many
configurations were tried. `paper` writes a journal and no manifest, so it is never evidence.

## Layout

| Path | What it is |
| --- | --- |
| `configs/btc.yaml` | The one profile. Nothing is layered or merged into it. |
| `src/nautilus_zerodte/config.py` | The pydantic schema. Unknown keys are errors. |
| `src/nautilus_zerodte/gates.py` | Pure gates: SESSION, OPERATIONAL, LIQUIDITY, EDGE, GREEK. |
| `src/nautilus_zerodte/pricing.py` | Black-76 and the realized-volatility estimator. |
| `src/nautilus_zerodte/costs.py` | The capped fee function the gate and the backtest venue share. |
| `src/nautilus_zerodte/journal.py` | Buffered JSONL audit trail and the gate report. |
| `src/nautilus_zerodte/strategy.py` | The strategy: two LIMIT IOC leg orders and their FSM. |
| `src/nautilus_zerodte/node.py` | Backtest runner: summary, manifest, trial registry. |
| `src/nautilus_zerodte/recorder.py` | `record` and `convert`. |
| `src/nautilus_zerodte/synthetic.py` | The synthetic catalog. Plumbing only. |
| `src/nautilus_zerodte/cli.py` | The six commands and the live gate. |
| `src/nautilus_zerodte/venues/` | Deribit: backtest venue, fee and fill models, live clients. |
| `docs/` | `quant/` method notes and the guardrail table; `decisions.md`, the decision log. |

## Known limits

- Live order submission has never been run. No keys exist. Testnet only, by design.
- NautilusTrader's own position PnL is expected to be wrong in a live node for these options: the
  adapter marks them inverse and only the backtest rewrites that flag. Unverified.
- The backtest engine does not settle options at expiry. A position left open at expiry stays
  open, the run is flagged not evidence, and the strategy stops entering (`EXPIRED_OPEN`).
- A strategy started with open positions halts (`OPEN_POSITIONS_AT_START`). It does not adopt them.
- One recording converts to one catalog. Several recorded days cannot yet be merged into one.
- No walk-forward, deflated Sharpe, PBO, sweep or attribution tooling exists. The trial registry
  is the only piece.
- Linear USDC options are unsupported: the fee model raises.
- NautilusTrader 1.x is end of life upstream and 2.0 is a release candidate (rc10, 2026-11-30).
  A port is ahead.

## Removed in the reset

The Interactive Brokers and SPY path; the actor layer (session, regime, ingestion, selector);
approval and diversification; the skeleton strategies; the learning module; combo-instrument
entry and the kill-switch plan built around it; the nine-layer YAML config; the perpetual delta
hedge; the hand-written reading notes and the old plans. All of it is in git history.
