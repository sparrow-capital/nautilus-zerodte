"""CLI: the live gate, the live node wiring behind `paper`, and the other commands.

Nothing here connects anywhere: the node builder is patched, or a node is built and never run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from nautilus_trader.common.enums import ComponentState
from nautilus_trader.core.nautilus_pyo3 import DeribitEnvironment
from typer.testing import CliRunner

from nautilus_zerodte.cli import app
from nautilus_zerodte.config import LIVE_ENV_VAR
from nautilus_zerodte.gates import GateStage
from nautilus_zerodte.journal import Journal
from nautilus_zerodte.recorder import ConvertSummary, RecordSummary, run_recorder
from nautilus_zerodte.venues import deribit_live

PROFILE = Path(__file__).resolve().parents[1] / "configs" / "btc.yaml"
# The names the adapter reads by itself, which is why the profile names others.
MAINNET_VARS = ("DERIBIT_API_KEY", "DERIBIT_API_SECRET")
TESTNET_VARS = ("DERIBIT_TESTNET_API_KEY", "DERIBIT_TESTNET_API_SECRET")
BUILD = "nautilus_zerodte.venues.deribit_live.build_live_node"
RUN = "nautilus_zerodte.venues.deribit_live.run_node"
LIVE = {LIVE_ENV_VAR: "1"}
KEY = "sentinel-key-value"


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch, app_config) -> None:
    """A developer shell that exports venue keys must not change what these tests do."""
    profile_vars = (app_config.live.api_key_env, app_config.live.api_secret_env)
    for name in MAINNET_VARS + TESTNET_VARS + profile_vars:
        monkeypatch.delenv(name, raising=False)


def _profile(tmp_path: Path, *, testnet: bool = True) -> Path:
    """The committed profile with allow_live on, so that no committed profile has it."""
    data = yaml.safe_load(PROFILE.read_text(encoding="utf-8"))
    data["allow_live"] = True
    data["live"]["testnet"] = testnet
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _invoke(*args: object, env: dict[str, str] | None = None):
    return CliRunner().invoke(app, [str(arg) for arg in args], env=env)


def _paper(*args: str, profile: Path = PROFILE, env: dict[str, str] | None = None, failures=()):
    """Invoke `paper` with the node builder and runner patched out."""
    with patch(BUILD, return_value=MagicMock()) as build, patch(RUN) as run:
        run.return_value = [*failures]
        return _invoke("paper", "-c", profile, *args, env=env), build, run


def _expect(result, exit_code: int, *texts: str) -> str:
    """The exit code, and each text in the output. Returns the output for further checks."""
    assert result.exit_code == exit_code, result.output
    for text in texts:
        assert text in result.output
    return result.output


def _refused(result, build: MagicMock, *reasons: str) -> str:
    """Refused outright: exit 2 with the reasons, no mode banner, nothing built."""
    output = _expect(result, 2, "REFUSING TO START", *reasons)
    assert "MODE:" not in output
    build.assert_not_called()
    return output


def test_live_refused_without_the_env_var(tmp_path) -> None:
    result, build, _ = _paper("--live", profile=_profile(tmp_path))
    assert "allow_live" not in _refused(result, build, f"{LIVE_ENV_VAR}=1 in the environment")


def test_live_refused_without_profile_allow_live() -> None:
    result, build, _ = _paper("--live", env=LIVE)
    assert LIVE_ENV_VAR not in _refused(result, build, "allow_live: true in the profile")


@pytest.mark.parametrize("value", ["", "0", "false", "no", "live"])
def test_live_refused_when_the_env_var_is_not_an_opt_in(tmp_path, value) -> None:
    result, build, _ = _paper("--live", profile=_profile(tmp_path), env={LIVE_ENV_VAR: value})
    _refused(result, build)


def test_mainnet_live_refused_even_with_all_three_opt_ins(tmp_path) -> None:
    result, build, _ = _paper("--live", profile=_profile(tmp_path, testnet=False), env=LIVE)
    _refused(result, build, "mainnet live is disabled until the promotion checklist passes")


def test_profile_and_env_var_without_the_flag_do_not_go_live(tmp_path) -> None:
    result, build, _ = _paper(profile=_profile(tmp_path), env=LIVE)
    assert "MODE: LIVE" not in _expect(result, 0, "MODE: OBSERVE")
    assert build.call_args.kwargs["submit"] is False


def test_live_granted_on_testnet_with_all_three_opt_ins(tmp_path) -> None:
    result, build, run = _paper("--live", profile=_profile(tmp_path), env=LIVE)
    _expect(result, 0, "MODE: LIVE - REAL ORDERS WILL BE SUBMITTED")
    assert build.call_args.kwargs["submit"] is True
    run.assert_called_once()


def test_default_paper_run_is_observe_and_submits_nothing() -> None:
    result, build, run = _paper()
    _expect(result, 0, "MODE: OBSERVE", "NO orders are sent")
    assert build.call_args.kwargs["submit"] is False
    run.assert_called_once()


def test_build_only_never_runs_the_node() -> None:
    result, build, run = _paper("--build-only")
    _expect(result, 0, "MODE: BUILD ONLY")
    assert build.call_args.kwargs["submit"] is False
    build.return_value.dispose.assert_called_once()
    run.assert_not_called()


def test_build_only_and_live_are_mutually_exclusive(tmp_path) -> None:
    result, build, _ = _paper("--live", "--build-only", profile=_profile(tmp_path), env=LIVE)
    _expect(result, 2, "mutually exclusive")
    build.assert_not_called()


def test_banner_prints_before_the_node_is_built() -> None:
    def build(*args: object, **kwargs: object) -> MagicMock:
        print("<<node built here>>")
        return MagicMock()

    with patch(BUILD, side_effect=build), patch(RUN, return_value=[]):
        output = _expect(_invoke("paper", "-c", PROFILE), 0)
    assert output.index("MODE: OBSERVE") < output.index("<<node built here>>")


def test_paper_exits_non_zero_when_the_node_never_started() -> None:
    result, _, _ = _paper(failures=["node never started"])
    _expect(result, 1, "FAILED: node never started")


def test_live_refused_when_a_key_variable_is_missing(tmp_path, app_config) -> None:
    """All three opt-ins, testnet, an empty secret: refused by the real builder, no node built."""
    names = app_config.live
    env = LIVE | {names.api_key_env: KEY, names.api_secret_env: ""}
    with patch("nautilus_zerodte.venues.deribit_live.TradingNode") as node_class:
        result = _invoke("paper", "-c", _profile(tmp_path), "--live", env=env)
    output = _expect(result, 2, "REFUSING TO START", names.api_secret_env)
    # The variable that is set is not named, and no value is ever printed.
    assert names.api_key_env not in output and KEY not in output
    node_class.assert_not_called()


@pytest.mark.parametrize("name", MAINNET_VARS + TESTNET_VARS)
def test_data_only_session_refused_when_the_adapter_would_find_credentials(
    monkeypatch, app_config, name
) -> None:
    """A data-only node must not be authenticated by whatever the shell exports."""
    testnet = name in TESTNET_VARS
    monkeypatch.setenv(name, KEY)
    with pytest.raises(ValueError, match=name) as refused:
        deribit_live.data_client_config(app_config, testnet=testnet)
    assert KEY not in str(refused.value)
    # The other environment's variables are not read for this one, and no key is carried.
    other = deribit_live.data_client_config(app_config, testnet=not testnet)
    environment = DeribitEnvironment.MAINNET if testnet else DeribitEnvironment.TESTNET
    assert (other.environment, other.api_key, other.api_secret) == (environment, None, None)


def test_live_venue_refuses_a_profile_for_another_venue(app_config) -> None:
    market = app_config.market.model_copy(update={"venue": "ELSEWHERE"})
    config = app_config.model_copy(update={"market": market})
    for client_config in (deribit_live.data_client_config, deribit_live.exec_client_config):
        with pytest.raises(ValueError, match="no live venue for 'ELSEWHERE'"):
            client_config(config)


def test_observe_node_config_has_no_execution_client(app_config, tmp_path) -> None:
    """Without `submit` there is nothing in the node that could send an order."""
    config = deribit_live.live_node_config(app_config, journal_path=tmp_path / "j", submit=False)
    assert config.exec_clients == {}
    assert config.exec_engine.reconciliation is False
    assert config.data_clients["DERIBIT"].api_key is None
    assert config.strategies[0].config["dry_run"] is True
    # Observing reads the real market even on a testnet profile; only orders follow live.testnet.
    assert app_config.live.testnet is True
    assert config.data_clients["DERIBIT"].environment == DeribitEnvironment.MAINNET


def test_observe_node_config_refused_when_credentials_are_in_the_environment(
    monkeypatch, app_config, tmp_path
) -> None:
    monkeypatch.setenv("DERIBIT_API_KEY", KEY)
    with pytest.raises(ValueError, match="DERIBIT_API_KEY"):
        deribit_live.live_node_config(app_config, journal_path=tmp_path / "j.jsonl", submit=False)


def test_live_node_config_submits_through_an_execution_client(
    monkeypatch, app_config, tmp_path
) -> None:
    monkeypatch.setenv(app_config.live.api_key_env, KEY)
    monkeypatch.setenv(app_config.live.api_secret_env, "sentinel-secret-value")
    config = deribit_live.live_node_config(app_config, journal_path=tmp_path / "j", submit=True)
    exec_client = config.exec_clients["DERIBIT"]
    assert (exec_client.api_key, exec_client.api_secret) == (KEY, "sentinel-secret-value")
    assert exec_client.environment == DeribitEnvironment.TESTNET
    assert config.exec_engine.reconciliation is True
    assert config.strategies[0].config["dry_run"] is False
    # The adapter logs a half-masked key at INFO; that component's INFO lines are dropped.
    assert config.logging.log_component_levels == {"ExecClient-DERIBIT": "WARNING"}
    # The kernel writes the node config, key included, beside a stream. So no stream.
    assert config.streaming is None
    # The start-up check in run_node outlasts every phase of the kernel's own start-up.
    phases = (config.timeout_connection, config.timeout_reconciliation, config.timeout_portfolio)
    assert deribit_live.LIVE_STARTUP_TIMEOUT_SECS > sum(phases)


def _built_node_facts(config, tmp_path, *, submit: bool) -> tuple[list[list[str]], str, bool]:
    """Build and dispose the real node. Building constructs clients; nothing connects."""
    # Under pytest the kernel will not create an event loop of its own, so hand it one.
    asyncio.set_event_loop(asyncio.new_event_loop())
    try:
        node = deribit_live.build_live_node(config, journal_path=tmp_path / "j", submit=submit)
        engines = (node.kernel.exec_engine, node.kernel.data_engine)
        clients = [[client.value for client in engine.registered_clients] for engine in engines]
        (strategy,) = node.trader.strategies()
        node.dispose()  # closes the loop
    finally:
        asyncio.set_event_loop(None)
    return clients, str(strategy.id), strategy.config.dry_run


def test_observe_node_is_built_with_the_strategy_and_no_execution_client(
    app_config, tmp_path
) -> None:
    facts = _built_node_facts(app_config, tmp_path, submit=False)
    assert facts == ([[], ["DERIBIT"]], app_config.strategy_id, True)


def test_submitting_node_is_built_with_an_execution_client(
    monkeypatch, app_config, tmp_path
) -> None:
    """A LIVE banner over a node that cannot submit would be a lie about what is running."""
    monkeypatch.setenv(app_config.live.api_key_env, KEY)
    monkeypatch.setenv(app_config.live.api_secret_env, "sentinel-secret-value")
    facts = _built_node_facts(app_config, tmp_path, submit=True)
    assert facts == ([["DERIBIT"], ["DERIBIT"]], app_config.strategy_id, False)


def _fake_node(*, starts: bool) -> MagicMock:
    """The surface `run_node` uses, on a real event loop. `stops` holds each stop's loop time."""
    loop = asyncio.new_event_loop()
    node = MagicMock(stops=[], began=loop.time())
    node.kernel = SimpleNamespace(loop=loop, is_running=lambda: False)
    node.trader.state = ComponentState.RUNNING if starts else ComponentState.READY
    # A 2 s backstop ends a run that nothing stopped, without counting as a stop: a missing
    # start-up check must fail an assertion here, not hang the suite.
    node.run.side_effect = lambda: (loop.call_later(2.0, loop.stop), loop.run_forever())
    node.stop.side_effect = lambda: (node.stops.append(loop.time()), loop.stop())
    node.dispose.side_effect = loop.close
    return node


@pytest.mark.parametrize(("startup", "duration"), [(0.01, None), (30.0, 0.01)])
def test_run_node_stops_and_reports_a_node_that_never_started(startup, duration) -> None:
    """By the start-up check, or by a duration that ends first: never an idle node or exit 0."""
    node = _fake_node(starts=False)
    (failure,) = deribit_live.run_node(node, startup_timeout_secs=startup, duration_secs=duration)
    assert "never started" in failure
    assert len(node.stops) == 1
    node.dispose.assert_called_once()


def test_run_node_leaves_a_started_node_running_until_its_duration() -> None:
    node = _fake_node(starts=True)
    assert deribit_live.run_node(node, startup_timeout_secs=0.01, duration_secs=0.2) == []
    # Stopped once, by the duration timer at 0.2 s and not the start-up check at 0.01 s. The
    # bound sits between the two; a slow machine only stops later, which still passes.
    (stopped_at,) = node.stops
    assert stopped_at - node.began >= 0.1
    node.dispose.assert_called_once()


def _record(tmp_path: Path, *args: object, failures: tuple[str, ...] = ()):
    """Invoke `record` with the recorder patched to return a summary."""
    summary = RecordSummary("abc-123", tmp_path / "rec" / "stream", 1000, 20, 40, 3, [*failures])
    with patch("nautilus_zerodte.recorder.run_recorder", return_value=summary) as run:
        return _invoke("record", "-c", PROFILE, *args), run


def test_record_prints_its_banner_the_summary_and_the_convert_command(tmp_path) -> None:
    out = tmp_path / "rec"
    result, run = _record(tmp_path, "--out", out, "--duration-secs", "5")
    convert = f"convert --stream {out / 'stream'} --catalog {out / 'catalog'} --instance-id abc-123"
    _expect(result, 0, "MODE: RECORD - public market data only, no execution client", convert)
    assert "Quotes:      20 across 3 instruments" in result.output
    assert (run.call_args.args[1], run.call_args.kwargs) == (out, {"duration_secs": 5.0})
    # Without --out, a stamped directory under data/streams.
    default = _record(tmp_path)[1].call_args.args[1]
    assert (default.parent, default.name[-1]) == (Path("data") / "streams", "Z")


def test_record_exits_non_zero_on_a_failed_recording(tmp_path) -> None:
    result, _ = _record(tmp_path, failures=("no quotes were received",))
    # Nothing to convert, so no next step is offered.
    assert "convert --stream" not in _expect(result, 1, "FAILED: no quotes were received")


def test_record_refused_when_credentials_are_in_the_environment(tmp_path) -> None:
    """Through the real recorder: refused before any node is constructed."""
    with patch("nautilus_zerodte.recorder.TradingNode") as node_class:
        result = _invoke("record", "-c", PROFILE, "--out", tmp_path, env={"DERIBIT_API_KEY": KEY})
    assert KEY not in _expect(result, 2, "REFUSING TO START", "DERIBIT_API_KEY")
    node_class.assert_not_called()


def test_run_recorder_fails_a_run_that_received_no_quotes(app_config, tmp_path) -> None:
    """Exit code 0 from a recorder that recorded nothing would keep a supervisor happy."""
    tick = SimpleNamespace(instrument_id=SimpleNamespace(value="AN-OPTION.VENUE"))

    def deliver(node: MagicMock, **kwargs: float) -> list[str]:
        node.trader.add_actor.call_args.args[0].on_quote_tick(tick)
        return []

    with patch("nautilus_zerodte.recorder.TradingNode") as node, patch(RUN, return_value=[]) as run:
        silent = run_recorder(app_config, tmp_path / "silent")
        run.side_effect = deliver
        heard = run_recorder(app_config, tmp_path / "heard")
    assert node.call_args.kwargs["config"].exec_clients == {}
    assert silent.failures == ["no quotes were received"]
    assert (heard.quotes, heard.instruments, heard.failures) == (1, 1, [])


def test_convert_prints_the_summary_and_the_backtest_command(tmp_path) -> None:
    summary = ConvertSummary("abc-123", instruments=3, quotes=20, greeks=40, catalog_bytes=5000)
    stream, catalog = tmp_path / "stream", tmp_path / "catalog"
    with patch("nautilus_zerodte.recorder.convert_stream", return_value=summary) as convert:
        result = _invoke("convert", "--stream", stream, "--catalog", catalog, "--instance-id", "x")
    convert.assert_called_once_with(stream, catalog, instance_id="x")
    _expect(result, 0, "Instruments: 3\nQuotes:      20\nGreeks:      40\n")
    assert f"nautilus-zerodte backtest --config <profile> --catalog {catalog}" in result.output
    assert "stream can be deleted once the catalog is verified" in result.output


def test_convert_refusal_is_exit_code_two(tmp_path) -> None:
    result = _invoke("convert", "--stream", tmp_path, "--catalog", tmp_path / "catalog")
    _expect(result, 2, "convert refused", "is not a recorder stream directory")
    assert not (tmp_path / "catalog").exists()


def test_journal_prints_event_counts_and_the_gate_report(tmp_path) -> None:
    journal = Journal(tmp_path / "journal.jsonl", now_ns=lambda: 1_800_000_000_000_000_000)
    journal.record(GateStage.LIFECYCLE, {"event": "STRATEGY_START"})
    for stage, rule in [(GateStage.SESSION, "late")] * 2 + [(GateStage.EDGE, "thin")]:
        journal.record(stage, {"event": "GATE_REJECT", "breached_rules": [rule]})
    journal.flush()
    counts = ("Entries: 4", "GATE_REJECT: 3", "STRATEGY_START: 1", "rejected: 3", "late: 2")
    output = _expect(_invoke("journal", "--path", journal.path), 0, *counts)
    # Most frequent first.
    assert output.index("SESSION: 2") < output.index("EDGE: 1")
    # A run directory is read as the journal inside it.
    assert _invoke("journal", "--path", tmp_path).output == output


def test_journal_refuses_a_path_with_no_journal(tmp_path) -> None:
    for path in (tmp_path / "nope.jsonl", tmp_path):
        _expect(_invoke("journal", "--path", path), 2, "no journal at")


def test_journal_refuses_a_file_in_another_schema_without_a_traceback(tmp_path) -> None:
    old = tmp_path / "latest.jsonl"
    old.write_text('{"entry_id": "x", "ts": "2026-09-06T00:00:00Z", "stage": "LEARNING"}\n')
    _expect(_invoke("journal", "--path", old), 2, "is not a journal this version can read")


def test_synth_then_backtest_end_to_end(tmp_path) -> None:
    catalog, run_dir = tmp_path / "catalog", tmp_path / "run"
    backtest = ("backtest", "-c", PROFILE, "--catalog", catalog, "--run-dir", run_dir)
    # Before the catalog exists the backtest is refused, not run on nothing.
    _expect(_invoke(*backtest), 2, "backtest refused")
    synth = _invoke("synth", "--out", catalog, "--seed", "7")
    _expect(synth, 0, "Plumbing only, never evidence", f"--catalog {catalog}")
    result = _invoke(*backtest)
    # A synthetic catalog can never be evidence, and the first line says so.
    assert _expect(result, 0, "Gate evaluations:").startswith("PLUMBING RUN - not evidence")
    # The journal command reads the run to the same report.
    journal = _expect(_invoke("journal", "--path", run_dir), 0)
    assert journal.strip() in result.output
