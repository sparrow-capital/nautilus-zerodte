"""Command line: backtest, paper, record, convert, synth, journal.

NautilusTrader and the venue adapter are imported inside the commands that need them, so the
live gate in `paper` runs, and is tested, before any of it is loaded.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import typer

from nautilus_zerodte.config import LIVE_ENV_VAR, load_config, runs_dir
from nautilus_zerodte.journal import Journal, event_counts, gate_report

app = typer.Typer(
    name="nautilus-zerodte", help="0DTE options research on NautilusTrader.", no_args_is_help=True
)

JOURNAL_FILE = "journal.jsonl"
_RULE = "=" * 72


def _banner(mode: str, **rows: object) -> None:
    # Callers print this before anything is built or connected, so an operator who stops
    # reading after the first screenful has still seen whether orders can be sent.
    typer.echo(f"{_RULE}\n  MODE: {mode}\n{_RULE}")
    for label, value in rows.items():
        typer.echo(f"  {label:<10} {value}")
    typer.echo(_RULE)


def _utc_stamp() -> str:
    # Wall-clock time names run and stream directories. It reaches nothing else.
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _refuse(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code=2)


def _exit_on(failures: list[str]) -> None:
    for failure in failures:
        typer.echo(f"FAILED: {failure}", err=True)
    if failures:
        raise typer.Exit(code=1)


def _journal_report(path: Path) -> str:
    entries = Journal.load(path)
    report = gate_report(entries)
    lines = [f"Journal: {path}", f"Entries: {len(entries)}"]
    lines += [f"  {event}: {count}" for event, count in sorted(event_counts(entries).items())]
    lines.append(
        f"Gate evaluations: {report.evaluations}, passed: {report.passed}, "
        f"rejected: {report.rejected}"
    )
    for title, counts in (("stage", report.by_stage), ("rule", report.by_rule)):
        if counts:
            lines.append(f"Rejections by {title}:")
            ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            lines += [f"  {name}: {count}" for name, count in ranked]
    return "\n".join(lines)


@app.command()
def backtest(
    config: Path = typer.Option(..., "--config", "-c", help="Profile YAML path."),
    catalog: Path = typer.Option(..., "--catalog", help="Parquet catalog directory."),
    run_dir: Path | None = typer.Option(
        None, "--run-dir", help="Empty directory for this run (default: under the runs dir)."
    ),
) -> None:
    """Run the strategy over a catalog and print the summary and the gate report."""
    app_config = load_config(config)
    from nautilus_zerodte.node import format_summary, run_backtest

    try:
        summary = run_backtest(app_config, catalog, run_dir=run_dir)
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        raise _refuse(f"backtest refused: {exc}") from exc
    typer.echo(format_summary(summary))
    typer.echo("")
    typer.echo(_journal_report(summary.run_dir / JOURNAL_FILE))


@app.command()
def paper(
    config: Path = typer.Option(..., "--config", "-c", help="Profile YAML path."),
    build_only: bool = typer.Option(
        False, "--build-only", help="Build the node and exit without running it."
    ),
    live: bool = typer.Option(
        False,
        "--live",
        help=(
            "Submit orders. Also requires allow_live: true in the profile and "
            f"{LIVE_ENV_VAR}=1 in the environment."
        ),
    ),
    duration_secs: float | None = typer.Option(
        None, "--duration-secs", help="Stop after this many seconds (default: run until stopped)."
    ),
) -> None:
    """Run the strategy against the venue's live market data.

    Three modes. The default submits nothing.
      (no flags)    OBSERVE    - run, evaluate gates, journal intents, submit nothing
      --build-only  BUILD ONLY - construct the node and exit without running it
      --live        LIVE       - submit orders, and only with all three opt-ins
    """
    app_config = load_config(config)
    if build_only and live:
        raise _refuse("--build-only and --live are mutually exclusive.")
    if live:
        # Three independent opt-ins on purpose: a copied profile, a stale shell or a habitual
        # flag is each survivable on its own. Refuse loudly and never downgrade to OBSERVE:
        # quietly doing something else is how someone believes orders are going out when they
        # are not.
        reasons = []
        if not app_config.allow_live:
            reasons.append("missing opt-in: allow_live: true in the profile")
        if os.environ.get(LIVE_ENV_VAR, "").strip().lower() not in {"1", "true", "yes"}:
            reasons.append(f"missing opt-in: {LIVE_ENV_VAR}=1 in the environment")
        if not app_config.live.testnet:
            reasons.append(
                "live.testnet is false: mainnet live is disabled until the promotion "
                "checklist passes"
            )
        if reasons:
            raise _refuse(
                "REFUSING TO START: --live was requested but not granted.\n"
                + "\n".join(f"  - {reason}" for reason in reasons)
            )
        mode = "LIVE - REAL ORDERS WILL BE SUBMITTED"
    elif build_only:
        mode = "BUILD ONLY - the node is constructed and never run"
    else:
        mode = "OBSERVE - gates run and intents are journalled, NO orders are sent"

    journal_path = runs_dir() / f"{_utc_stamp()}-paper" / JOURNAL_FILE
    _banner(
        mode,
        Venue=f"{app_config.market.venue} ({'TESTNET' if live else 'MAINNET public data'})",
        Trader=app_config.trader_id,
        Strategy=app_config.strategy_id,
        Journal=journal_path,
    )
    from nautilus_zerodte.venues import deribit_live

    journal_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        node = deribit_live.build_live_node(app_config, journal_path=journal_path, submit=live)
    except ValueError as exc:
        raise _refuse(f"REFUSING TO START: {exc}") from exc
    typer.echo("Node built.")
    if build_only:
        node.dispose()
        return

    typer.echo("Starting node - Ctrl+C to stop.")
    failures = deribit_live.run_node(
        node,
        startup_timeout_secs=deribit_live.LIVE_STARTUP_TIMEOUT_SECS,
        duration_secs=duration_secs,
    )
    typer.echo(_journal_report(journal_path))
    typer.echo(f"Run dir: {journal_path.parent}")
    _exit_on(failures)


@app.command()
def record(
    config: Path = typer.Option(..., "--config", "-c", help="Profile YAML path."),
    out: Path | None = typer.Option(
        None, "--out", help="Directory for this recording (default: data/streams/<UTC stamp>)."
    ),
    duration_secs: float | None = typer.Option(
        None, "--duration-secs", help="Stop after this many seconds (default: at series expiry)."
    ),
) -> None:
    """Record the nearest option series and its underlying from public market data."""
    app_config = load_config(config)
    out = out or Path("data") / "streams" / _utc_stamp()
    _banner(
        "RECORD - public market data only, no execution client",
        Venue=app_config.market.venue,
        Output=out,
    )
    from nautilus_zerodte.recorder import run_recorder

    try:
        summary = run_recorder(app_config, out, duration_secs=duration_secs)
    except ValueError as exc:
        raise _refuse(f"REFUSING TO START: {exc}") from exc
    typer.echo(f"Recording:   {summary.instance_id}")
    typer.echo(f"Stream:      {summary.stream_dir} ({summary.stream_bytes} bytes)")
    typer.echo(f"Quotes:      {summary.quotes} across {summary.instruments} instruments")
    typer.echo(f"Greeks:      {summary.greeks}")
    _exit_on(summary.failures)
    typer.echo(
        f"Next: nautilus-zerodte convert --stream {summary.stream_dir} "
        f"--catalog {summary.stream_dir.parent / 'catalog'} --instance-id {summary.instance_id}"
    )


@app.command()
def convert(
    stream: Path = typer.Option(..., "--stream", help="A recording's stream directory."),
    catalog: Path = typer.Option(..., "--catalog", help="New, empty catalog directory."),
    instance_id: str | None = typer.Option(
        None, "--instance-id", help="Which recording, when the stream directory holds several."
    ),
) -> None:
    """Convert a recorded stream into a Parquet catalog a backtest can read."""
    from nautilus_zerodte.recorder import convert_stream

    try:
        summary = convert_stream(stream, catalog, instance_id=instance_id)
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        raise _refuse(f"convert refused: {exc}") from exc
    typer.echo(f"Recording:   {summary.instance_id}")
    typer.echo(f"Catalog:     {catalog} ({summary.catalog_bytes} bytes)")
    typer.echo(f"Instruments: {summary.instruments}")
    typer.echo(f"Quotes:      {summary.quotes}")
    typer.echo(f"Greeks:      {summary.greeks}")
    typer.echo(f"Next: nautilus-zerodte backtest --config <profile> --catalog {catalog}")
    typer.echo(
        "The feather stream can be deleted once the catalog is verified: a stream is about "
        "8 GB a day, a catalog about a tenth of that."
    )


@app.command()
def synth(
    out: Path = typer.Option(..., "--out", help="Directory for the synthetic catalog."),
    seed: int = typer.Option(7, "--seed", help="Seed of the synthetic market."),
) -> None:
    """Build a synthetic catalog, so a first backtest can run before any data is recorded."""
    from nautilus_zerodte.synthetic import build_synthetic_catalog

    try:
        path = build_synthetic_catalog(out, seed=seed)
    except (FileExistsError, ValueError) as exc:
        raise _refuse(f"synth refused: {exc}") from exc
    typer.echo(f"Synthetic catalog: {path} (seed {seed}). Plumbing only, never evidence.")
    typer.echo(f"Next: nautilus-zerodte backtest --config <profile> --catalog {path}")


@app.command()
def journal(
    path: Path = typer.Option(..., "--path", "-p", help="JSONL journal file, or a run directory."),
) -> None:
    """Event counts and the gate report of a journal."""
    if path.is_dir():
        path = path / JOURNAL_FILE
    if not path.is_file():
        raise _refuse(f"no journal at {path}")
    try:
        typer.echo(_journal_report(path))
    except ValueError as exc:
        # A journal written before the reset has another schema; say so instead of a traceback.
        first = str(exc).splitlines()[0]
        raise _refuse(f"{path} is not a journal this version can read: {first}") from exc


if __name__ == "__main__":
    app()
