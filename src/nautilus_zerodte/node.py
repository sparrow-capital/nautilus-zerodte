"""Backtest runner: a profile and a catalog in; a summary, a manifest and a trial line out.

NautilusTrader's BacktestNode does the work. This module chooses the data, applies the venue's
instrument fix, reads the numbers back out of the engine cache, and records what a result
needs before it can be cited (hard rule 3): config, git SHA, catalog hash, data range, seed.
"""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import nautilus_trader
from nautilus_trader.backtest.config import (
    BacktestDataConfig,
    BacktestEngineConfig,
    BacktestRunConfig,
)
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.node import BacktestNode
from nautilus_trader.config import ImportableStrategyConfig, LoggingConfig
from nautilus_trader.core.datetime import unix_nanos_to_iso8601
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.instruments import CryptoOption
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

from nautilus_zerodte.config import (
    STRATEGY_CONFIG_PATH,
    STRATEGY_PATH,
    AppConfig,
    MarketConfig,
    runs_dir,
    strategy_kwargs,
)
from nautilus_zerodte.synthetic import SYNTHETIC_MARKER
from nautilus_zerodte.venues import deribit

TRIALS_FILE = "trials.jsonl"


@dataclass(frozen=True)
class BacktestSummary:
    run_dir: Path
    # False if any reason below applies. Only an evidence run may be cited.
    evidence: bool
    not_evidence_reasons: tuple[str, ...]
    n_fills: int
    n_closed_positions: int
    n_open_positions: int
    win_rate: float | None
    # By currency code. Net is after commissions.
    realized_pnl_net: dict[str, Decimal]
    realized_pnl_gross: dict[str, Decimal]
    commissions: dict[str, Decimal]
    balance_change: dict[str, Decimal]

    def to_json_dict(self) -> dict[str, Any]:
        def plain(value: Decimal | Path) -> str:
            # Amounts as strings, so they survive JSON exactly. Never exponent notation.
            return f"{value:f}" if isinstance(value, Decimal) else str(value)

        return json.loads(json.dumps(asdict(self), default=plain))


def run_backtest(
    config: AppConfig,
    catalog_path: Path | str,
    *,
    run_dir: Path | None = None,
    strategies: list[ImportableStrategyConfig] | None = None,
) -> BacktestSummary:
    """Run one backtest over a catalog. Writes summary.json and manifest.json into `run_dir`.

    `strategies` replaces the profile's strategy; the manifest records what actually ran.
    """
    started = datetime.now(UTC)
    market = config.market
    if market.venue != deribit.VENUE:
        msg = f"no backtest venue for {market.venue!r}"
        raise ValueError(msg)
    catalog_path = Path(catalog_path).resolve()
    if not catalog_path.is_dir():
        msg = f"catalog {catalog_path} is not a directory"
        raise FileNotFoundError(msg)

    catalog = ParquetDataCatalog(str(catalog_path))
    option_ids = _option_ids(catalog, market)
    if not option_ids:
        msg = (
            f"catalog {catalog_path} has no {market.venue} options on "
            f"{market.option_underlying} settled in {market.option_settlement}"
        )
        raise ValueError(msg)
    if catalog.query_first_timestamp(QuoteTick, market.underlying_id) is None:
        msg = f"catalog {catalog_path} has no quotes for {market.underlying_id}"
        raise ValueError(msg)

    run_dir = run_dir or runs_dir() / f"{started:%Y%m%dT%H%M%SZ}-backtest"
    run_dir.mkdir(parents=True, exist_ok=True)
    # The journal appends and the summary overwrites, so a reused directory would mix two runs.
    if any(run_dir.iterdir()):
        msg = f"{run_dir} is not empty; a run directory holds exactly one run"
        raise FileExistsError(msg)

    if strategies is None:
        kwargs = strategy_kwargs(config, journal_path=run_dir / "journal.jsonl", dry_run=False)
        strategies = [
            ImportableStrategyConfig(
                strategy_path=STRATEGY_PATH, config_path=STRATEGY_CONFIG_PATH, config=kwargs
            )
        ]
    venue_config = deribit.backtest_venue_config(config)
    # No chunk_size: streaming mode makes results depend on the chunk size.
    run_config = BacktestRunConfig(
        engine=BacktestEngineConfig(
            trader_id=config.trader_id,
            # Not bypassed: an engine error must be visible.
            logging=LoggingConfig(log_level="ERROR"),
            strategies=strategies,
        ),
        venues=[venue_config],
        data=[
            BacktestDataConfig(
                catalog_path=str(catalog_path),
                catalog_fs_protocol="file",
                data_cls=f"nautilus_trader.model.data:{data_cls}",
                instrument_ids=instrument_ids,
            )
            for data_cls, instrument_ids in (
                ("QuoteTick", [market.underlying_id, *option_ids]),
                ("OptionGreeks", option_ids),
            )
        ],
        raise_exception=True,
        # The numbers are read from the engine cache after the run.
        dispose_on_completion=False,
    )

    catalog_hash = catalog_sha256(catalog_path)
    node = BacktestNode(configs=[run_config])
    try:
        node.build()
        engine = node.get_engine(run_config.id)
        for instrument in engine.cache.instruments():
            fixed = deribit.linearize_option(instrument)
            if fixed is not instrument:
                # Replaces the cache entry and the matching engine for that instrument.
                engine.add_instrument(fixed)
        result = node.run()[0]
        numbers = _numbers(engine, Venue(market.venue))
    finally:
        node.dispose()

    git_sha, git_dirty = _git_state()
    reasons: list[str] = []
    if config.plumbing:
        reasons.append("profile is marked plumbing")
    if (catalog_path / SYNTHETIC_MARKER).exists():
        reasons.append("catalog is synthetic")
    if numbers["n_open_positions"]:
        reasons.append(f"{numbers['n_open_positions']} position(s) still open at the end")
    if git_sha is None:
        reasons.append("no git commit SHA")
    elif git_dirty:
        reasons.append("git tree is dirty")
    summary = BacktestSummary(
        run_dir=run_dir, evidence=not reasons, not_evidence_reasons=tuple(reasons), **numbers
    )

    config_dump = config.model_dump(mode="json")
    config_hash = hashlib.sha256(json.dumps(config_dump, sort_keys=True).encode()).hexdigest()
    manifest = {
        "started_at": started.isoformat(),
        "config": config_dump,
        "config_sha256": config_hash,
        "strategies": [strategy.dict() for strategy in strategies],
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "catalog_path": str(catalog_path),
        "catalog_sha256": catalog_hash,
        "data_start": unix_nanos_to_iso8601(result.backtest_start),
        "data_end": unix_nanos_to_iso8601(result.backtest_end),
        "fill_model_seed": venue_config.fill_model.config["random_seed"],
        "nautilus_trader_version": nautilus_trader.__version__,
        "python_version": platform.python_version(),
    }
    _write_json(run_dir / "manifest.json", manifest)
    _write_json(run_dir / "summary.json", summary.to_json_dict())

    # The trial registry (T10): every backtest counts towards the number of trials a result is
    # deflated by, so this is append-only and there is no way to switch it off.
    trial = {key: manifest[key] for key in ("started_at", "config_sha256", "catalog_sha256")}
    trial |= {**summary.to_json_dict(), "run": run_dir.name}
    del trial["run_dir"]
    trials_path = runs_dir() / TRIALS_FILE
    trials_path.parent.mkdir(parents=True, exist_ok=True)
    with trials_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(trial, sort_keys=True) + "\n")
    return summary


def format_summary(summary: BacktestSummary) -> str:
    """A short plain-text block for a human. The first line says whether the run may be cited."""
    reasons = "; ".join(summary.not_evidence_reasons)
    headline = "EVIDENCE" if summary.evidence else f"PLUMBING RUN - not evidence: {reasons}"
    win_rate = "n/a" if summary.win_rate is None else f"{summary.win_rate:.1%}"
    lines = [
        headline,
        f"run dir:            {summary.run_dir}",
        f"fills:              {summary.n_fills}",
        f"positions:          {summary.n_closed_positions} closed, {summary.n_open_positions} open",
        f"win rate:           {win_rate}",
        f"realized PnL net:   {_amounts(summary.realized_pnl_net)}",
        f"realized PnL gross: {_amounts(summary.realized_pnl_gross)}",
        f"commissions:        {_amounts(summary.commissions)}",
        f"balance change:     {_amounts(summary.balance_change)}",
    ]
    return "\n".join(lines)


def catalog_sha256(root: Path) -> str:
    """Content hash of a catalog: every file's relative path, size and bytes, in path order."""
    digest = hashlib.sha256()
    files = sorted(
        (path.relative_to(root).as_posix(), path) for path in root.rglob("*") if path.is_file()
    )
    for name, path in files:
        digest.update(f"{name}\0{path.stat().st_size}\0".encode())
        # Streamed: a recorded catalog does not fit in memory.
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
    return digest.hexdigest()


def _option_ids(catalog: ParquetDataCatalog, market: MarketConfig) -> list[str]:
    return sorted(
        str(instrument.id)
        for instrument in catalog.instruments()
        if isinstance(instrument, CryptoOption)
        and instrument.id.venue.value == market.venue
        and instrument.underlying.code == market.option_underlying
        and instrument.settlement_currency.code == market.option_settlement
    )


def _numbers(engine: BacktestEngine, venue: Venue) -> dict[str, Any]:
    cache = engine.cache
    account = cache.account_for_venue(venue)
    start = {b.currency.code: b.total.as_decimal() for b in account.events[0].balances}
    end = {currency.code: b.total.as_decimal() for currency, b in account.balances().items()}

    # Seeded with the account's currencies so a run with no trades reports zero, not nothing.
    commissions = dict.fromkeys(end, Decimal(0))
    fills = [e for order in cache.orders() for e in order.events if isinstance(e, OrderFilled)]
    for fill in fills:
        code = fill.commission.currency.code
        commissions[code] = commissions.get(code, Decimal(0)) + fill.commission.as_decimal()

    # NETTING reuses one position id per instrument and strategy: the earlier closed cycles of
    # a re-opened position are in position_snapshots(), not positions().
    positions = [*cache.positions(), *cache.position_snapshots()]
    closed = [p for p in positions if p.is_closed]
    net = dict.fromkeys(end, Decimal(0))
    for position in positions:
        code = position.realized_pnl.currency.code
        net[code] = net.get(code, Decimal(0)) + position.realized_pnl.as_decimal()
    wins = sum(1 for p in closed if p.realized_pnl.as_decimal() > 0)
    gross = {code: amount + commissions.get(code, Decimal(0)) for code, amount in net.items()}
    return {
        "n_fills": len(fills),
        "n_closed_positions": len(closed),
        "n_open_positions": len(positions) - len(closed),
        "win_rate": wins / len(closed) if closed else None,
        "realized_pnl_net": net,
        "realized_pnl_gross": gross,
        "commissions": commissions,
        "balance_change": {code: end[code] - start.get(code, Decimal(0)) for code in end},
    }


def _git_state() -> tuple[str | None, bool | None]:
    """Commit SHA and dirty flag of the working directory's repository; (None, None) if unknown.

    Not this file's directory: an installed package can sit inside some other repository.
    """
    try:
        sha, status = (
            subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout
            for args in (("rev-parse", "HEAD"), ("status", "--porcelain"))
        )
    except OSError, subprocess.CalledProcessError:
        return None, None
    return sha.strip(), bool(status.strip())


def _amounts(by_currency: dict[str, Decimal]) -> str:
    return ", ".join(f"{amount:f} {code}" for code, amount in sorted(by_currency.items())) or "none"


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
