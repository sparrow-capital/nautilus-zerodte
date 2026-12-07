"""Recorder: series selection, what the actor subscribes to and when it exits, stream convert.

All offline. The actor runs against a bare message bus and a test clock; the stream is written
with the same writer the kernel uses.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual, Instrument
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog
from nautilus_trader.persistence.writer import StreamingFeatherWriter
from nautilus_trader.portfolio.portfolio import Portfolio

from nautilus_zerodte.recorder import Recorder, RecorderActorConfig, convert_stream, select_series
from nautilus_zerodte.synthetic import synthetic_option, synthetic_perp

NS = 1_000_000_000
NOW = 1_800_000_000 * NS
NEAR = NOW + 3_600 * NS
FAR = NOW + 90_000 * NS
INSTANCE = "11111111-2222-4333-8444-555555555555"
MARKET = {"option_underlying": "BTC", "option_settlement": "BTC"}


def _option(strike: int, expiry_ns: int, **changes: object) -> CryptoOption:
    """A call as the live adapter defines it, with `changes` made to its dict form."""
    option = synthetic_option(strike, is_call=True, expiry_ns=expiry_ns, activation_ns=0)
    return CryptoOption.from_dict(CryptoOption.to_dict(option) | changes)


PERP = synthetic_perp()
CALL_A, CALL_B, FAR_CALL = _option(70_000, NEAR), _option(71_000, NEAR), _option(70_000, FAR)
EXPIRED = _option(70_000, NOW - NS)


def _ids(*instruments: Instrument) -> list[str]:
    return [instrument.id.value for instrument in instruments]


def _select(*instruments: Instrument) -> list[str]:
    return _ids(*select_series(instruments, now_ns=NOW, venue_name="DERIBIT", **MARKET))


def test_select_series_takes_every_option_at_the_nearest_unexpired_expiry() -> None:
    assert _select(FAR_CALL, CALL_B, CALL_A, PERP) == _ids(CALL_A, CALL_B)
    # Expiring exactly now counts as expired: there is nothing left to record.
    assert _select(EXPIRED, _option(71_000, NOW), FAR_CALL) == _ids(FAR_CALL)
    assert _select(EXPIRED, PERP) == []


def test_select_series_ignores_other_underlyings_settlements_and_venues() -> None:
    # Each of these expires sooner than the wanted series, so a missing filter would pick it.
    sooner = NEAR - NS
    others = [
        _option(70_000, sooner, id="ETH-SOONER.DERIBIT", underlying="ETH"),
        _option(70_000, sooner, id="BTC_USDC-SOONER.DERIBIT", settlement_currency="USDC"),
        _option(70_000, sooner, id="BTC-SOONER.ELSEWHERE"),
    ]
    assert _select(*others, CALL_A) == _ids(CALL_A)


class _Harness:
    """A Recorder registered the way a trader registers it, with no engine behind the bus."""

    def __init__(self, instruments: list[Instrument], **overrides: object) -> None:
        self.clock = TestClock()
        self.clock.set_time(NOW)
        msgbus = MessageBus(trader_id=TraderId("TEST-001"), clock=self.clock)
        cache = Cache()
        for instrument in instruments:
            cache.add_instrument(instrument)
        self.commands: list = []
        self.shutdowns: list[str] = []
        msgbus.register(endpoint="DataEngine.execute", handler=self.commands.append)
        msgbus.subscribe(
            topic="commands.system.shutdown", handler=lambda cmd: self.shutdowns.append(cmd.reason)
        )
        settings = {"venue": "DERIBIT", "underlying_id": PERP.id.value, "exit_delay_secs": 60.0}
        self.recorder = Recorder(RecorderActorConfig(**(settings | MARKET | overrides)))
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=self.clock)
        self.recorder.register_base(portfolio, msgbus, cache, self.clock)
        self.recorder.start()

    def advance_to(self, ts_ns: int) -> None:
        for event in self.clock.advance_time(ts_ns):
            event.handle()

    def subscriptions(self) -> list[tuple[str, str]]:
        return [(type(cmd).__name__, cmd.instrument_id.value) for cmd in self.commands]


def test_recorder_subscribes_the_nearest_series_and_its_underlying() -> None:
    harness = _Harness([PERP, CALL_A, CALL_B, FAR_CALL], greeks_interval="100ms")
    assert (harness.recorder.failures, harness.shutdowns) == ([], [])
    assert harness.subscriptions() == [
        ("SubscribeQuoteTicks", PERP.id.value),
        ("SubscribeQuoteTicks", CALL_A.id.value),
        ("SubscribeOptionGreeks", CALL_A.id.value),
        ("SubscribeQuoteTicks", CALL_B.id.value),
        ("SubscribeOptionGreeks", CALL_B.id.value),
    ]
    # The configured greeks interval reaches the venue.
    assert harness.commands[-1].params == {"interval": "100ms"}


def test_recorder_refuses_to_record_when_no_series_is_unexpired() -> None:
    """Nothing to record is a failure and a shutdown, not an idle recorder."""
    harness = _Harness([PERP, EXPIRED])
    (failure,) = harness.recorder.failures
    assert "no unexpired" in failure
    assert (harness.subscriptions(), harness.shutdowns) == ([], [failure])


def test_recorder_refuses_to_record_when_the_underlying_is_unknown() -> None:
    """A series without its underlying cannot be backtested, so it is not recorded."""
    harness = _Harness([CALL_A])
    assert harness.recorder.failures == [f"{PERP.id} is not in the instrument cache"]
    assert (harness.subscriptions(), harness.shutdowns) == ([], harness.recorder.failures)


def test_recorder_shuts_down_once_the_series_has_expired_and_the_delay_has_passed() -> None:
    harness = _Harness([PERP, CALL_A, FAR_CALL])
    harness.advance_to(NEAR + 59 * NS)
    assert harness.shutdowns == []
    harness.advance_to(NEAR + 60 * NS)
    assert harness.shutdowns == ["recorded series expired; restart to record the next one"]
    # One series per process: it did not move on to the next expiry.
    assert ("SubscribeQuoteTicks", FAR_CALL.id.value) not in harness.subscriptions()


def test_recorder_shuts_down_after_the_duration() -> None:
    harness = _Harness([PERP, CALL_A], duration_secs=30.0)
    harness.advance_to(NOW + 29 * NS)
    assert harness.shutdowns == []
    harness.advance_to(NOW + 30 * NS)
    assert harness.shutdowns == ["recorder duration elapsed"]


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One recording as the kernel writes it: definitions first, then ticks, same writer.

    Shared by the module, so a test that changes the stream copies it first.
    """
    stream = tmp_path_factory.mktemp("recorded") / "stream"
    # Two quoted calls with greeks, their perpetual, and a listed call nobody quoted.
    instruments = [PERP, CALL_A, CALL_B, FAR_CALL]
    cache = Cache()
    for instrument in instruments:
        cache.add_instrument(instrument)
    writer = StreamingFeatherWriter(
        path=str(stream / "live" / INSTANCE),
        cache=cache,
        clock=TestClock(),
        fs_protocol="file",
        include_types=[QuoteTick, OptionGreeks, CryptoOption, CryptoPerpetual],
    )
    for instrument in instruments:
        writer.write(instrument)
    # delta, gamma, vega, theta, rho, mark, bid and ask vol, underlying price, open interest.
    greeks = (0.5, 0.0002, 8.0, -400.0, 0.0, 60.0, 59.0, 61.0, 70_000.0, 0.0)
    ticks = [(PERP, 0), (CALL_A, 0), (PERP, NS), (CALL_B, NS), (CALL_A, 2 * NS)]
    for instrument, offset in ticks:
        price, size, ts_ns = instrument.price_increment, instrument.lot_size, NOW + offset
        writer.write(QuoteTick(instrument.id, price, price, size, size, ts_ns, ts_ns))
        if instrument is not PERP:
            writer.write(OptionGreeks(instrument.id, *greeks, ts_ns, ts_ns))
    writer.close()
    # Every node construction leaves a directory, even one that died before connecting.
    (stream / "live" / "00000000-dead-4000-8000-000000000000").mkdir()
    return stream


def test_convert_stream_writes_a_catalog_a_backtest_can_query(recorded, tmp_path) -> None:
    summary = convert_stream(recorded, tmp_path / "catalog")
    # The directory that never recorded is not a second recording.
    assert summary.instance_id == INSTANCE
    assert (summary.instruments, summary.quotes, summary.greeks) == (3, 5, 3)
    assert summary.catalog_bytes > 0
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    # Only what was quoted: the stream also held a listed option with no data.
    assert sorted(_ids(*catalog.instruments())) == sorted(_ids(CALL_A, CALL_B, PERP))
    # The filtered lookups a backtest makes.
    (option,) = catalog.instruments(instrument_ids=_ids(CALL_A))
    assert CryptoOption.to_dict(option) == CryptoOption.to_dict(CALL_A)
    assert isinstance(catalog.instruments(instrument_ids=_ids(PERP))[0], CryptoPerpetual)
    assert len(catalog.quote_ticks(instrument_ids=_ids(PERP))) == 2
    # Field by field: `==` on a tick read back from a catalog aborts the process in this engine.
    times = [NOW, NOW + 2 * NS]
    quotes = catalog.quote_ticks(instrument_ids=_ids(CALL_A))
    assert [(q.ts_init, str(q.bid_price)) for q in quotes] == [(t, "0.0001") for t in times]
    greeks = catalog.query(data_cls=OptionGreeks, identifiers=_ids(CALL_A))
    assert [(g.ts_init, g.delta, g.mark_iv) for g in greeks] == [(t, 0.5, 60.0) for t in times]


def test_convert_stream_refuses_a_non_empty_catalog_directory(recorded, tmp_path) -> None:
    """Converting never adds to, or overwrites, an existing catalog."""
    (tmp_path / "keep.txt").write_text("someone's data", encoding="utf-8")
    with pytest.raises(FileExistsError, match="is not empty"):
        convert_stream(recorded, tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["keep.txt"]


def test_convert_stream_needs_the_instance_id_when_two_recordings_share_a_stream(
    recorded, tmp_path
) -> None:
    stream, other = tmp_path / "stream", "99999999-2222-4333-8444-555555555555"
    shutil.copytree(recorded, stream)
    shutil.copytree(stream / "live" / INSTANCE, stream / "live" / other)
    # The second recording never heard from one of the calls.
    shutil.rmtree(stream / "live" / other / "quote_tick" / CALL_B.id.value)
    with pytest.raises(ValueError, match="pass the instance id"):
        convert_stream(stream, tmp_path / "ambiguous")
    assert not (tmp_path / "ambiguous").exists()
    summary = convert_stream(stream, tmp_path / "catalog", instance_id=other)
    assert (summary.instance_id, summary.instruments, summary.quotes) == (other, 2, 4)
    with pytest.raises(FileNotFoundError, match="no recording"):
        convert_stream(stream, tmp_path / "missing", instance_id="not-an-instance")
