# Evaluation

How a change to a number in `configs/btc.yaml` should be judged.

**Not implemented:** walk-forward splits, purge and embargo, CPCV, PBO, PSR and DSR, sweeps, cost
stress, null baselines, bootstrap intervals, the holdout budget, a backtest-to-paper comparison,
and any report. Sections 2 to 10 are the method to build to, not a description of code.

**What exists:** `backtest` over one catalog, its gate report and manifest, `runs/trials.jsonl`.

## 1. What you can do today

1. Record a series and convert it (`README.md`). A run on a synthetic catalog is not evidence.
2. Run `backtest`. Read the gate report first: the rule with the most rejections is the number
   that binds. `GATE_SUMMARY` counters are exact; a `GATE_REJECT` line is written only when the
   reason changes.
3. Change one number, commit, rerun. A dirty tree makes the run not evidence.
4. Compare runs through their manifests. A different `catalog_sha256` is different data and the
   runs are not comparable. A different `git_sha` confounds them unless the diff is understood.

This supports finding which gate stops the strategy and what one day's fills cost. It supports
no statistic: one catalog is one expiry, the profile allows one entry per session, and recorded
days cannot yet be merged, so a run is a few trades at most. Do not compute a Sharpe ratio.

Each `PNL` journal line carries `edge_predicted_bps` and `edge_realized_bps`. Across enough round
trips, regress realized on predicted and require an intercept near zero and a slope near one
(T7). That regression is not written.

**The trial registry.** `backtest` appends one JSON line per run to `trials.jsonl` in the runs
directory: run name, `started_at`, `config_sha256`, `catalog_sha256`, `evidence` with its
reasons, and the summary numbers. Nothing switches it off and nothing reads it yet. It lives
under `runs/`, which is not in git, so it counts trials on one machine, and `ZERODTE_RUNS_DIR`
moves it. N for any deflation is every line in it, across every session, not the last sweep.

## 2. Split before you look

- **Walk-forward across time.** Never a random shuffle: market data is not IID.
- **Purge and embargo.** Drop training samples whose outcome window overlaps a test window, and
  leave a gap after each test window. A trade spanning a boundary leaks the answer across it.
- **Anchored or rolling is a decision.** State which and why.

## 3. Prefer CPCV to a single holdout

One holdout run is a point estimate with no error bar. Combinatorially purged cross-validation
gives a distribution of out-of-sample paths. From it compute PBO: the probability that the
configuration chosen in-sample lands below the median out-of-sample. PBO above about 0.5 means
the selection is no better than chance; discard the sweep. Report the dispersion across paths.

## 4. Sweeps and neighbourhood stability

Declare the parameter space before the sweep runs. Every configuration tried is a trial and goes
in the registry, reported or not. The winner's neighbours must also be profitable: a sharp peak
in parameter space is overfitting, a plateau is a signal. Prefer the centre of a plateau.

## 5. Cost stress

Rerun the candidate at 2x fees, fills one tick worse and displayed size halved, all at once. An
edge that dies under stress was in the cost model, not the market. `docs/quant/execution.md` has
the measured venue costs.

## 6. Null baselines

"Beats zero" is not a result. The candidate must beat the same structure entered at random times
with matched trade count and holding period; for a premium-selling structure, a matched short
strangle at the same delta; and a stationary block bootstrap of its own return series (blocks
keep the autocorrelation).

## 7. Deflated statistics

Do not report a raw Sharpe ratio: it assumes IID, near-normal returns, and option returns are
skewed and fat-tailed. Report instead:

| Statistic | Why |
| --- | --- |
| PSR | Corrects Sharpe for skew, kurtosis and sample length. |
| DSR | PSR with the benchmark set by the trial count. Answers "found, or searched for". |
| PBO | Probability the selection procedure is overfitting. |
| CVaR at 95 and 99 | Tail loss. Decides survivability. |
| Max drawdown | Path risk, which Sharpe does not see. |
| Effective N | Trades inside one regime are correlated. Adjust the count for autocorrelation. |
| Cost as a fraction of gross PnL | An edge smaller than the cost model's error is untradeable. |

State the minimum backtest length for the target Sharpe and the trial count. If the recorded
history is shorter, say so instead of reporting the number.

## 8. Holdout budget

A holdout may be opened more than once, but every opening is a registered trial. Never re-tune
on it and rerun. Forward time is the only holdout that cannot be peeked at: OBSERVE runs accrue
unseen data every day.

## 9. Paper parity

Run OBSERVE over a live window, record the same window, and compare the intents with a backtest
of that recording. A divergence is a bug to fix before the result is trusted. OBSERVE fills
nothing, so only decisions can be compared. Both read mainnet public data, so the two see the
same books; this comparison has not been run yet.

## 10. Decide and write it down

A profitable run whose PnL has a signed unexplained residual is not adopted
(`docs/quant/attribution.md`). An adopted change gets an entry in `docs/decisions.md` with the
run directories it rests on and what would reverse it.

## Reporting rules

- Risk before return: max drawdown, the loss distribution, the worst trade and the worst day.
- Every number names the run it came from; a run is citable only with its `manifest.json`.
- Every point estimate carries an interval.
- State the trial count next to every headline statistic, and how many runs were not reported.
