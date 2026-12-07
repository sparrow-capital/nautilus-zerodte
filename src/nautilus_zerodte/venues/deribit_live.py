"""Deribit as a live venue: client configs, the trading node, and running a node to its stop.

Everything that knows the adapter's classes, enums and credential variables is here.

ponytail: one live venue, so callers import this module by name and `run_node`, which is not
venue-specific, lives here too. Ceiling: one venue. Upgrade path: a lookup keyed on
`config.market.venue`, with `run_node` moved out beside it.
"""

from __future__ import annotations

import os
from pathlib import Path

from nautilus_trader.adapters.deribit import DERIBIT
from nautilus_trader.adapters.deribit.config import (
    DeribitDataClientConfig,
    DeribitExecClientConfig,
)
from nautilus_trader.adapters.deribit.factories import (
    DeribitLiveDataClientFactory,
    DeribitLiveExecClientFactory,
)
from nautilus_trader.common.enums import ComponentState
from nautilus_trader.config import (
    ImportableStrategyConfig,
    InstrumentProviderConfig,
    LiveExecEngineConfig,
    LoggingConfig,
)
from nautilus_trader.core.nautilus_pyo3 import DeribitEnvironment, DeribitProductType
from nautilus_trader.live.config import TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual

from nautilus_zerodte.config import (
    STRATEGY_CONFIG_PATH,
    STRATEGY_PATH,
    AppConfig,
    strategy_kwargs,
)

# Client key in the node config and factory registry; also the venue name profiles must use.
VENUE_KEY = DERIBIT
DATA_CLIENT_FACTORY = DeribitLiveDataClientFactory
# The instrument classes the adapter produces for the products loaded below.
INSTRUMENT_TYPES: tuple[type, ...] = (CryptoOption, CryptoPerpetual)

# Enum values, not strings: the client rejects "OPTION". The perpetual is listed under FUTURE.
_PRODUCT_TYPES = (DeribitProductType.OPTION, DeribitProductType.FUTURE)
# The provider downloads every currency for the product types whatever `filters` or `load_ids`
# say, so the narrowing is done by whoever reads the cache.
_INSTRUMENT_PROVIDER = InstrumentProviderConfig(load_all=True)
# Keyed by `testnet`.
_ENVIRONMENT = {False: DeribitEnvironment.MAINNET, True: DeribitEnvironment.TESTNET}
# Given a config with no key, the adapter reads these from the environment by itself.
_AMBIENT_CREDENTIAL_VARS = {
    False: ("DERIBIT_API_KEY", "DERIBIT_API_SECRET"),
    True: ("DERIBIT_TESTNET_API_KEY", "DERIBIT_TESTNET_API_SECRET"),
}

# The kernel starts the trader only after connecting, reconciling and initialising the
# portfolio, each under its own timeout. A node not started once they are all spent never will
# be; the margin keeps the check clear of the kernel's own.
STARTUP_MARGIN_SECS = 5.0
_TIMEOUT_CONNECTION = 60.0
_TIMEOUT_RECONCILIATION = 30.0
_TIMEOUT_PORTFOLIO = 10.0
LIVE_STARTUP_TIMEOUT_SECS = (
    _TIMEOUT_CONNECTION + _TIMEOUT_RECONCILIATION + _TIMEOUT_PORTFOLIO + STARTUP_MARGIN_SECS
)
_NOT_STARTED = (ComponentState.PRE_INITIALIZED, ComponentState.READY)


def _require_venue(config: AppConfig) -> None:
    if config.market.venue != VENUE_KEY:
        msg = f"no live venue for {config.market.venue!r}"
        raise ValueError(msg)


def data_client_config(
    config: AppConfig, *, testnet: bool | None = None, public_only: bool = True
) -> DeribitDataClientConfig:
    """Market data client config. It never carries credentials.

    `testnet` defaults to the profile's. `public_only` refuses when the adapter would find
    credentials in the environment and authenticate the session on its own: a run that says
    it uses public data must not depend on what the shell happens to export.
    """
    _require_venue(config)
    if testnet is None:
        testnet = config.live.testnet
    ambient = [name for name in _AMBIENT_CREDENTIAL_VARS[testnet] if os.environ.get(name)]
    if public_only and ambient:
        msg = (
            f"{' and '.join(ambient)} set in the environment: the venue adapter would "
            "authenticate this data-only session with them. Unset them for this command."
        )
        raise ValueError(msg)
    return DeribitDataClientConfig(
        environment=_ENVIRONMENT[testnet],
        product_types=_PRODUCT_TYPES,
        instrument_provider=_INSTRUMENT_PROVIDER,
    )


def exec_client_config(config: AppConfig) -> DeribitExecClientConfig:
    """Execution client config, with the key and secret from the variables the profile names.

    A missing variable is an error that names it. No value is ever put in a message.
    """
    _require_venue(config)
    names = (config.live.api_key_env, config.live.api_secret_env)
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        msg = f"live submission needs {' and '.join(missing)} set in the environment"
        raise ValueError(msg)
    return DeribitExecClientConfig(
        api_key=os.environ[names[0]],
        api_secret=os.environ[names[1]],
        environment=_ENVIRONMENT[config.live.testnet],
        product_types=_PRODUCT_TYPES,
        instrument_provider=_INSTRUMENT_PROVIDER,
    )


def live_node_config(config: AppConfig, *, journal_path: Path, submit: bool) -> TradingNodeConfig:
    """Node config for `paper`. Without `submit` there is no execution client at all.

    Observing reads mainnet public data whatever `live.testnet` says: testnet books are not the
    market, and `live.testnet` only decides where orders may go.
    """
    return TradingNodeConfig(
        trader_id=config.trader_id,
        logging=LoggingConfig(
            log_level="WARNING",
            log_level_file="INFO",
            log_directory=str(journal_path.parent),
            log_file_name="node",
            log_colors=False,
            # Given a key, the adapter logs it half-masked at INFO. Hard rule 6 says not even
            # that, so the execution client's INFO lines are dropped.
            log_component_levels={f"ExecClient-{DERIBIT}": "WARNING"} if submit else None,
        ),
        exec_engine=LiveExecEngineConfig(reconciliation=submit),
        data_clients={
            VENUE_KEY: data_client_config(
                config, testnet=None if submit else False, public_only=not submit
            )
        },
        exec_clients={VENUE_KEY: exec_client_config(config)} if submit else {},
        strategies=[
            ImportableStrategyConfig(
                strategy_path=STRATEGY_PATH,
                config_path=STRATEGY_CONFIG_PATH,
                config=strategy_kwargs(config, journal_path=journal_path, dry_run=not submit),
            )
        ],
        timeout_connection=_TIMEOUT_CONNECTION,
        timeout_reconciliation=_TIMEOUT_RECONCILIATION,
        timeout_portfolio=_TIMEOUT_PORTFOLIO,
        # No `streaming` here, ever: the kernel would write this config, key and secret
        # included, to config.json beside the stream.
    )


def build_live_node(config: AppConfig, *, journal_path: Path, submit: bool) -> TradingNode:
    """A built node for `paper`. Building constructs the clients; nothing connects until run."""
    node = TradingNode(config=live_node_config(config, journal_path=journal_path, submit=submit))
    node.add_data_client_factory(VENUE_KEY, DATA_CLIENT_FACTORY)
    if submit:
        node.add_exec_client_factory(VENUE_KEY, DeribitLiveExecClientFactory)
    node.build()
    return node


def run_node(
    node: TradingNode, *, startup_timeout_secs: float, duration_secs: float | None = None
) -> list[str]:
    """Run a built node until it stops, then dispose it. Returns failures; empty is a clean run.

    Blocks until SIGINT or SIGTERM (the kernel handles both and stops cleanly), a component
    calling `shutdown_system`, or `duration_secs`.
    """
    loop = node.kernel.loop

    def stop_if_not_started() -> None:
        # When a client misses its timeout the kernel logs a warning and idles with the trader
        # never started. From outside that looks like a quiet market, so stop instead.
        if node.trader.state in _NOT_STARTED:
            node.stop()

    # Loop timers rather than the engine clock: these bound the process, and nothing in a
    # strategy or actor can see them.
    timers = [loop.call_later(startup_timeout_secs, stop_if_not_started)]
    if duration_secs is not None:
        timers.append(loop.call_later(duration_secs, node.stop))
    try:
        node.run()
    finally:
        for timer in timers:
            timer.cancel()
        started = node.trader.state not in _NOT_STARTED
        # run() can end with the kernel still up (it logs a RuntimeError and returns): stop it,
        # so the clients disconnect and the stream is closed.
        if node.kernel.is_running():
            node.stop()
        node.dispose()
    if started:
        return []
    return ["node never started: the venue clients did not connect, or it was stopped first"]
