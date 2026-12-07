"""Record one option series from public market data, then convert the stream to a catalog.

The recording node has a data client and nothing else: no execution client exists in it, so
nothing can submit an order. The actor only subscribes; the kernel's stream writer persists what
those subscriptions make the engine publish, as feather under <out>/stream/live/<instance_id>/.
Feather is large (about 8 GB a day for one series) and Parquet about a tenth of that, so the
workflow is record, convert, delete the stream.

One process records one series: the nearest unexpired expiry at start. It exits shortly after
that series expires and a supervisor (cron, launchd, a shell loop) starts the next. Rolling
inside the process leaks the old series' file handles, and one stream per expiry is a natural
unit to convert.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig
from nautilus_trader.core.datetime import unix_nanos_to_iso8601
from nautilus_trader.live.config import TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.enums import InstrumentClass
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog
from nautilus_trader.persistence.config import StreamingConfig
from nautilus_trader.persistence.funcs import class_to_filename, urisafe_identifier
from nautilus_trader.serialization.arrow.serializer import ArrowSerializer

from nautilus_zerodte.config import AppConfig
from nautilus_zerodte.venues import deribit_live as venue

_DATA_TYPES = (QuoteTick, OptionGreeks)
_NS = 1_000_000_000


def select_series(
    instruments: Iterable[Instrument],
    *,
    now_ns: int,
    venue_name: str,
    option_underlying: str,
    option_settlement: str,
) -> list[Instrument]:
    """The options on the underlying, settled in the currency, at the nearest unexpired expiry.

    Empty when there is none. The caller must treat that as a refusal, not as a quiet market.
    """
    options = [
        instrument
        for instrument in instruments
        if instrument.instrument_class == InstrumentClass.OPTION
        and instrument.id.venue.value == venue_name
        # A currency on a crypto option, a plain symbol on a listed option contract.
        and getattr(instrument.underlying, "code", instrument.underlying) == option_underlying
        and instrument.get_settlement_currency().code == option_settlement
        and instrument.expiration_ns > now_ns
    ]
    nearest = min((option.expiration_ns for option in options), default=None)
    return sorted(
        (option for option in options if option.expiration_ns == nearest),
        key=lambda option: option.id.value,
    )


class RecorderActorConfig(ActorConfig, frozen=True):
    venue: str
    underlying_id: str
    option_underlying: str
    option_settlement: str
    exit_delay_secs: float
    greeks_interval: str | None = None
    # Shut down this long after start. None runs until the series expires or a signal.
    duration_secs: float | None = None


class Recorder(Actor):
    """Subscribes quotes and greeks for one option series, and quotes for its underlying."""

    def __init__(self, config: RecorderActorConfig) -> None:
        super().__init__(config)
        self._underlying_id = InstrumentId.from_str(config.underlying_id)
        # Per instrument id. Not named `greeks`: Actor already has a read-only attribute of
        # that name.
        self.quote_counts: Counter[str] = Counter()
        self.greeks_counts: Counter[str] = Counter()
        self.failures: list[str] = []

    def on_start(self) -> None:
        config = self.config
        now_ns = self.clock.timestamp_ns()
        if self.cache.instrument(self._underlying_id) is None:
            self._refuse(f"{self._underlying_id} is not in the instrument cache")
            return
        series = select_series(
            self.cache.instruments(),
            now_ns=now_ns,
            venue_name=config.venue,
            option_underlying=config.option_underlying,
            option_settlement=config.option_settlement,
        )
        if not series:
            self._refuse(
                f"no unexpired {config.venue} option series on {config.option_underlying} "
                f"settled in {config.option_settlement}"
            )
            return

        self.subscribe_quote_ticks(self._underlying_id)
        params = {"interval": config.greeks_interval} if config.greeks_interval else None
        for option in series:
            self.subscribe_quote_ticks(option.id)
            self.subscribe_option_greeks(option.id, params=params)
        expiry_ns = series[0].expiration_ns
        self.log.info(
            f"Recording {len(series)} options expiring {unix_nanos_to_iso8601(expiry_ns)}"
        )
        self._shutdown_at(
            expiry_ns + int(config.exit_delay_secs * _NS),
            "recorded series expired; restart to record the next one",
        )
        if config.duration_secs is not None:
            self._shutdown_at(now_ns + int(config.duration_secs * _NS), "recorder duration elapsed")

    def on_stop(self) -> None:
        # Nothing to unsubscribe: the kernel disconnects the data client next. Defined because
        # the engine warns about an actor that does not override it.
        self.log.info("Recorder stopping")

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quote_counts[tick.instrument_id.value] += 1

    def on_option_greeks(self, greeks: OptionGreeks) -> None:
        self.greeks_counts[greeks.instrument_id.value] += 1

    def _refuse(self, reason: str) -> None:
        self.failures.append(reason)
        self.log.error(f"Refusing to record: {reason}")
        self.shutdown_system(reason)

    def _shutdown_at(self, ts_ns: int, reason: str) -> None:
        self.clock.set_time_alert_ns(reason, ts_ns, lambda _event: self.shutdown_system(reason))


@dataclass(frozen=True)
class RecordSummary:
    instance_id: str
    # What `convert_stream` takes. The files are under live/<instance_id>/ inside it.
    stream_dir: Path
    stream_bytes: int
    # Counted by the actor while it ran. The stream holds about a second more: the writer keeps
    # going until the data client has disconnected, after the actor has stopped.
    quotes: int
    greeks: int
    # Instruments that delivered at least one quote, the underlying included.
    instruments: int
    failures: list[str]


def run_recorder(
    config: AppConfig, out: Path, *, duration_secs: float | None = None
) -> RecordSummary:
    """Record until the series expires, `duration_secs` passes, or SIGINT/SIGTERM.

    Always the venue's production market data and never an execution client, whatever
    `config.live` says: a test network's books are not the market.
    """
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    stream_dir = out / "stream"
    node_config = TradingNodeConfig(
        trader_id="RECORDER-001",
        logging=LoggingConfig(
            log_level="WARNING",
            log_level_file="INFO",
            log_directory=str(out),
            log_file_name="node",
            log_colors=False,
        ),
        exec_engine=LiveExecEngineConfig(reconciliation=False),
        data_clients={venue.VENUE_KEY: venue.data_client_config(config, testnet=False)},
        exec_clients={},
        streaming=StreamingConfig(
            catalog_path=str(stream_dir),
            fs_protocol="file",
            # Exact classes: the writer's filter is `cls in include_types`, not isinstance.
            include_types=[*_DATA_TYPES, *venue.INSTRUMENT_TYPES],
            # The most a hard kill can lose.
            flush_interval_ms=1000,
        ),
        timeout_disconnection=5.0,
        # The default waits 10 s for order residuals; this node has no orders.
        timeout_post_stop=1.0,
    )
    node = TradingNode(config=node_config)
    recorder = Recorder(
        RecorderActorConfig(
            venue=config.market.venue,
            underlying_id=config.market.underlying_id,
            option_underlying=config.market.option_underlying,
            option_settlement=config.market.option_settlement,
            exit_delay_secs=config.recorder.exit_delay_secs,
            greeks_interval=config.recorder.greeks_interval,
            duration_secs=duration_secs,
        )
    )
    node.trader.add_actor(recorder)
    node.add_data_client_factory(venue.VENUE_KEY, venue.DATA_CLIENT_FACTORY)
    node.build()

    # Connecting is the whole of start-up here: reconciliation is off, and a portfolio with no
    # orders or positions initialises at once.
    failures = venue.run_node(
        node, startup_timeout_secs=node_config.timeout_connection + venue.STARTUP_MARGIN_SECS
    )
    failures += recorder.failures
    quotes = sum(recorder.quote_counts.values())
    if not failures and quotes == 0:
        # Exit code 0 from a recorder that recorded nothing would keep a supervisor happy.
        failures.append("no quotes were received")
    instance_id = str(node.instance_id)
    return RecordSummary(
        instance_id=instance_id,
        stream_dir=stream_dir,
        stream_bytes=_dir_bytes(stream_dir / "live" / instance_id),
        quotes=quotes,
        greeks=sum(recorder.greeks_counts.values()),
        instruments=len(recorder.quote_counts),
        failures=failures,
    )


@dataclass(frozen=True)
class ConvertSummary:
    instance_id: str
    instruments: int
    quotes: int
    greeks: int
    catalog_bytes: int


def convert_stream(
    stream: Path, catalog_out: Path, *, instance_id: str | None = None
) -> ConvertSummary:
    """Convert one recording's feather stream into a new Parquet catalog at `catalog_out`.

    Only instruments that have quotes are written: the stream holds every definition the venue
    lists, and the catalog is the recorded series and its underlying.

    ponytail: one recording, one catalog; a non-empty `catalog_out` is refused. Ceiling: a
    backtest spans one expiry. Upgrade path: append recordings to one catalog and let the
    catalog consolidate them.

    A feather file cut off mid-write by a hard kill is not handled: the converter drops that
    file's rows, and a torn instrument file fails the convert.
    """
    live = stream / "live"
    if not live.is_dir():
        msg = f"{stream} is not a recorder stream directory (no live/ inside)"
        raise FileNotFoundError(msg)
    # Every node construction leaves an instance directory, even one that died before
    # connecting. Only those with quote files are recordings.
    quote_table = class_to_filename(QuoteTick)
    instances = sorted(path.name for path in live.iterdir() if (path / quote_table).is_dir())
    if instance_id is None:
        if len(instances) != 1:
            msg = f"expected one recording under {live}, found {instances}; pass the instance id"
            raise ValueError(msg)
        instance_id = instances[0]
    elif instance_id not in instances:
        msg = f"no recording {instance_id} under {live}; found {instances}"
        raise FileNotFoundError(msg)
    if catalog_out.exists() and (not catalog_out.is_dir() or any(catalog_out.iterdir())):
        msg = f"{catalog_out} is not empty; convert writes a new catalog and never adds to one"
        raise FileExistsError(msg)
    catalog_out.mkdir(parents=True, exist_ok=True)

    source = ParquetDataCatalog(str(stream))
    dest = ParquetDataCatalog(str(catalog_out))
    for data_cls in _DATA_TYPES:
        source.convert_stream_to_data(
            instance_id, data_cls, other_catalog=dest, subdirectory="live"
        )
    quote_dir = catalog_out / "data" / quote_table
    recorded = {path.name for path in quote_dir.iterdir()} if quote_dir.is_dir() else set()
    if not recorded:
        msg = f"no quotes could be converted from {live / instance_id}"
        raise ValueError(msg)

    # Definitions are read from the stream's flat `<type>_<ts>.feather` files and written with
    # write_data: the converter's own instrument output is one flat file, which
    # `catalog.instruments(instrument_ids=...)` cannot find.
    latest: dict[str, Instrument] = {}
    for cls in venue.INSTRUMENT_TYPES:
        for path in sorted((live / instance_id).glob(f"{class_to_filename(cls)}_*.feather")):
            with path.open("rb") as handle:
                table = pa.ipc.open_stream(handle).read_all()
            # A definition published again later replaces the earlier one.
            latest |= {
                instrument.id.value: instrument
                for instrument in ArrowSerializer.deserialize(data_cls=cls, batch=table)
            }
    instruments = [latest[key] for key in sorted(latest) if urisafe_identifier(key) in recorded]
    dest.write_data(instruments)
    return ConvertSummary(
        instance_id=instance_id,
        instruments=len(instruments),
        quotes=_parquet_rows(quote_dir),
        greeks=_parquet_rows(catalog_out / "data" / class_to_filename(OptionGreeks)),
        catalog_bytes=_dir_bytes(catalog_out),
    )


def _parquet_rows(directory: Path) -> int:
    # From file metadata: loading a day of ticks to count them would not fit in memory.
    return sum(pq.read_metadata(path).num_rows for path in directory.rglob("*.parquet"))


def _dir_bytes(directory: Path) -> int:
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
