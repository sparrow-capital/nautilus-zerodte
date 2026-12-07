"""A deterministic synthetic market, so the whole pipeline can run before any data is recorded.

Plumbing, never evidence: the catalog root carries a marker file and the backtest runner
refuses to call a run on it evidence. The instruments are built exactly as the live adapter
defines them, inverse flag included, so the load-time fix is exercised on every run.
"""

from __future__ import annotations

import math
import random
import shutil
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from nautilus_trader.core.datetime import dt_to_unix_nanos
from nautilus_trader.model.currencies import BTC, USD
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.enums import OptionKind
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

from nautilus_zerodte.pricing import SECONDS_PER_YEAR, black76_greeks, black76_price
from nautilus_zerodte.venues.deribit import VENUE

SYNTHETIC_MARKER = "SYNTHETIC"

_NS = 1_000_000_000
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_PERP_DISPLAYED_USD = 50_000


def synthetic_perp() -> CryptoPerpetual:
    symbol = Symbol("BTC-PERPETUAL")
    return CryptoPerpetual(
        instrument_id=InstrumentId(symbol, Venue(VENUE)),
        raw_symbol=symbol,
        base_currency=BTC,
        quote_currency=USD,
        settlement_currency=BTC,
        is_inverse=True,
        price_precision=1,
        size_precision=0,
        price_increment=Price.from_str("0.5"),
        size_increment=Quantity.from_int(10),
        lot_size=Quantity.from_int(10),
        min_quantity=Quantity.from_int(10),
        maker_fee=Decimal("0.00015"),
        taker_fee=Decimal("0.00035"),
        ts_event=0,
        ts_init=0,
    )


def synthetic_option(
    strike: int, *, is_call: bool, expiry_ns: int, activation_ns: int
) -> CryptoOption:
    expiry = datetime.fromtimestamp(expiry_ns / _NS, tz=UTC)
    label = f"{expiry.day}{_MONTHS[expiry.month - 1]}{expiry.year % 100:02d}"
    symbol = Symbol(f"BTC-{label}-{strike}-{'C' if is_call else 'P'}")
    return CryptoOption(
        instrument_id=InstrumentId(symbol, Venue(VENUE)),
        raw_symbol=symbol,
        underlying=BTC,
        quote_currency=BTC,
        settlement_currency=BTC,
        is_inverse=True,
        option_kind=OptionKind.CALL if is_call else OptionKind.PUT,
        strike_price=Price.from_str(f"{strike}.0"),
        activation_ns=activation_ns,
        expiration_ns=expiry_ns,
        price_precision=4,
        size_precision=1,
        price_increment=Price.from_str("0.0001"),
        size_increment=Quantity.from_str("0.1"),
        lot_size=Quantity.from_str("0.1"),
        min_quantity=Quantity.from_str("0.1"),
        maker_fee=Decimal("0.0003"),
        taker_fee=Decimal("0.0003"),
        ts_event=0,
        ts_init=0,
    )


def build_synthetic_catalog(
    out: Path,
    *,
    seed: int = 7,
    start: str = "2026-05-19T05:00:00Z",
    end: str = "2026-05-19T07:45:00Z",
    expiry: str = "2026-05-19T08:00:00Z",
    spot: float = 72_000.0,
    realized_vol: float = 1.2,
    implied_vol: float = 0.6,
    half_spread_pct: float = 0.02,
    strikes: tuple[int, ...] = tuple(range(68_000, 76_001, 1_000)),
    underlying_step_secs: int = 5,
    option_step_secs: int = 10,
    displayed_size: float = 5.0,
) -> Path:
    """Write a one-expiry option chain and its perpetual to a catalog at `out`; return `out`.

    The perpetual follows a seeded geometric random walk at `realized_vol`. Options are marked
    with Black-76 at `implied_vol` off the perpetual's mid. Realized well above implied is
    deliberate: the reference strategy buys when its realized-vol fair value beats the price.
    Implied must not be too low either: the strike above the money then costs a tick or two,
    its one-tick spread is a large fraction of its price, and the leg-spread gate stops every
    entry. At 0.45 the profile's strategy never trades; from 0.55 to 0.8 it does on every seed
    tried.

    An existing synthetic catalog at `out` is replaced. Anything else there is left alone and
    the build fails, because a wrong path must not delete recorded data.
    """
    start_ns, end_ns, expiry_ns = (dt_to_unix_nanos(text) for text in (start, end, expiry))
    if not start_ns < end_ns <= expiry_ns or underlying_step_secs <= 0 or option_step_secs <= 0:
        msg = f"need start < end <= expiry and positive steps, got {start=} {end=} {expiry=}"
        raise ValueError(msg)

    if out.exists():
        is_synthetic = (out / SYNTHETIC_MARKER).is_file()
        is_empty_dir = out.is_dir() and not any(out.iterdir())
        if not (is_synthetic or is_empty_dir):
            msg = f"{out} exists and is not a synthetic catalog; refusing to overwrite it"
            raise FileExistsError(msg)
        shutil.rmtree(out)
    out.mkdir(parents=True)
    (out / SYNTHETIC_MARKER).write_text(
        "Synthetic market data from nautilus_zerodte.synthetic. Plumbing only, never evidence.\n",
        encoding="utf-8",
    )

    perp = synthetic_perp()
    # The engine rejects orders on a contract that is not yet active.
    activation_ns = min(start_ns, expiry_ns - 86_400 * _NS)
    options = [
        synthetic_option(strike, is_call=is_call, expiry_ns=expiry_ns, activation_ns=activation_ns)
        for strike in strikes
        for is_call in (True, False)
    ]

    # random.Random, not the module-level or numpy generators: no shared state to disturb.
    rng = random.Random(seed)
    perp_tick = float(perp.price_increment)
    step_ns = underlying_step_secs * _NS
    step_vol = realized_vol * math.sqrt(underlying_step_secs / SECONDS_PER_YEAR)
    quotes: list[QuoteTick] = []
    forwards: list[float] = []
    walk = spot
    for ts in range(start_ns, end_ns + 1, step_ns):
        bid = math.floor(walk / perp_tick) * perp_tick
        quotes.append(
            QuoteTick(
                instrument_id=perp.id,
                bid_price=perp.make_price(bid),
                ask_price=perp.make_price(bid + perp_tick),
                bid_size=perp.make_qty(_PERP_DISPLAYED_USD),
                ask_size=perp.make_qty(_PERP_DISPLAYED_USD),
                ts_event=ts,
                ts_init=ts,
            )
        )
        # Options are marked off the mid a reader of these quotes would compute.
        forwards.append(bid + perp_tick / 2)
        walk *= math.exp(step_vol * rng.gauss(0.0, 1.0) - 0.5 * step_vol * step_vol)

    option_tick = float(options[0].price_increment)
    greeks: list[OptionGreeks] = []
    for ts in range(start_ns, end_ns + 1, option_step_secs * _NS):
        forward = forwards[(ts - start_ns) // step_ns]
        t_years = (expiry_ns - ts) / _NS / SECONDS_PER_YEAR
        for option in options:
            model = {
                "forward": forward,
                "strike": float(option.strike_price),
                "t_years": t_years,
                "sigma": implied_vol,
                "is_call": option.option_kind == OptionKind.CALL,
            }
            # The premium is quoted in the underlying, the model prices in the forward's currency.
            mark = black76_price(**model) / forward
            bid_ticks = round(mark * (1.0 - half_spread_pct) / option_tick)
            ask_ticks = max(round(mark * (1.0 + half_spread_pct) / option_tick), bid_ticks + 1)
            # The venue publishes an empty side as price 0 with size 0.
            has_bid = bid_ticks > 0
            quotes.append(
                QuoteTick(
                    instrument_id=option.id,
                    bid_price=option.make_price(bid_ticks * option_tick),
                    ask_price=option.make_price(ask_ticks * option_tick),
                    bid_size=option.make_qty(displayed_size if has_bid else 0.0),
                    ask_size=option.make_qty(displayed_size),
                    ts_event=ts,
                    ts_init=ts,
                )
            )
            # Units and precision as the venue ticker reports them. Rounding also keeps the
            # files identical across platforms whose libm differs in the last bit.
            model_greeks = black76_greeks(**model)
            mark_iv = implied_vol * 100.0
            greeks.append(
                OptionGreeks(
                    instrument_id=option.id,
                    delta=round(model_greeks.delta, 5),
                    gamma=round(model_greeks.gamma, 5),
                    vega=round(model_greeks.vega, 5),
                    theta=round(model_greeks.theta, 5),
                    rho=0.0,
                    mark_iv=mark_iv,
                    # ponytail: the quoted spread is not inverted to a vol; nothing reads these
                    # yet. Upgrade: solve for the vol at each side if something does.
                    bid_iv=mark_iv if has_bid else 0.0,
                    ask_iv=mark_iv,
                    underlying_price=forward,
                    open_interest=0.0,
                    ts_event=ts,
                    ts_init=ts,
                )
            )

    catalog = ParquetDataCatalog(str(out))
    catalog.write_data([perp, *options])
    catalog.write_data(quotes)
    catalog.write_data(greeks)
    return out
