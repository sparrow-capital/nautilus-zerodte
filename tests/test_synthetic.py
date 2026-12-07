"""The synthetic market: adapter-shaped instruments, deterministic bytes, plausible quotes."""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest
from nautilus_trader.core.datetime import dt_to_unix_nanos
from nautilus_trader.model.data import OptionGreeks
from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

from nautilus_zerodte.node import catalog_sha256
from nautilus_zerodte.pricing import SECONDS_PER_YEAR, black76_greeks, black76_price
from nautilus_zerodte.synthetic import build_synthetic_catalog

PERP_ID = "BTC-PERPETUAL.DERIBIT"
START_NS = dt_to_unix_nanos("2026-05-19T05:00:00Z")
END_NS = dt_to_unix_nanos("2026-05-19T07:45:00Z")
EXPIRY_NS = dt_to_unix_nanos("2026-05-19T08:00:00Z")
STRIKES = range(68_000, 76_001, 1_000)
# A short window and two strikes: enough for the tests that only need some catalog.
SMALL = {"end": "2026-05-19T05:05:00Z", "strikes": (72_000, 76_000)}
# What the adapter reports for the perpetual and the options alike: no limits, no margins, and
# the inverse flag, so that every backtest exercises the load-time fix.
SHARED = dict.fromkeys(("max_quantity", "max_notional", "min_notional", "max_price", "min_price"))
SHARED |= {"tick_scheme_name": None, "info": None, "margin_init": "0", "margin_maint": "0"}
SHARED |= {"settlement_currency": "BTC", "is_inverse": True, "multiplier": "1"}
SHARED |= {"ts_event": 0, "ts_init": 0}


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> ParquetDataCatalog:
    return ParquetDataCatalog(str(build_synthetic_catalog(tmp_path_factory.mktemp("default"))))


def _quotes(catalog, instrument_id):
    return catalog.quote_ticks(instrument_ids=[instrument_id])


def test_perpetual_matches_the_adapter_definition(catalog):
    (perp,) = [i for i in catalog.instruments() if isinstance(i, CryptoPerpetual)]

    assert CryptoPerpetual.to_dict(perp) == SHARED | {
        "type": "CryptoPerpetual",
        "id": PERP_ID,
        "raw_symbol": "BTC-PERPETUAL",
        "base_currency": "BTC",
        "quote_currency": "USD",
        "price_precision": 1,
        "price_increment": "0.5",
        "size_precision": 0,
        "size_increment": "10",
        "lot_size": "10",
        "min_quantity": "10",
        "maker_fee": "0.00015",
        "taker_fee": "0.00035",
    }


def test_options_match_the_adapter_definition(catalog):
    options = [
        CryptoOption.to_dict(i) for i in catalog.instruments() if isinstance(i, CryptoOption)
    ]

    # A call and a put per strike, one expiry, named as the venue names them.
    names = [f"BTC-19MAY26-{strike}-{kind}" for strike in STRIKES for kind in "CP"]
    assert sorted(fields["raw_symbol"] for fields in options) == sorted(names)
    for fields in options:
        strike, kind = fields["raw_symbol"].split("-")[2:]
        # The engine rejects orders on a contract that is not yet active.
        assert fields.pop("activation_ns") <= START_NS
        assert fields == SHARED | {
            "type": "CryptoOption",
            "id": f"{fields['raw_symbol']}.DERIBIT",
            "raw_symbol": fields["raw_symbol"],
            "underlying": "BTC",
            "quote_currency": "BTC",
            "option_kind": "CALL" if kind == "C" else "PUT",
            "strike_price": f"{strike}.0",
            "expiration_ns": EXPIRY_NS,
            "price_precision": 4,
            "price_increment": "0.0001",
            "size_precision": 1,
            "size_increment": "0.1",
            "lot_size": "0.1",
            "min_quantity": "0.1",
            "maker_fee": "0.0003",
            "taker_fee": "0.0003",
        }


def test_same_arguments_give_byte_identical_files_whatever_the_global_rng_holds(catalog, tmp_path):
    random.seed(123)

    again = build_synthetic_catalog(tmp_path / "again")

    assert catalog_sha256(again) == catalog_sha256(Path(catalog.path))
    # And the build drew nothing from the global generator.
    assert random.random() == random.Random(123).random()


def test_a_different_seed_gives_a_different_market_and_a_rebuild_replaces_the_old_one(tmp_path):
    (tmp_path / "one").mkdir()  # an existing empty directory is not in the way
    one = catalog_sha256(build_synthetic_catalog(tmp_path / "one", seed=1, **SMALL))
    two = catalog_sha256(build_synthetic_catalog(tmp_path / "two", seed=2, **SMALL))

    assert one != two
    # Replaced in place: the marker at its root is what says it may be.
    assert catalog_sha256(build_synthetic_catalog(tmp_path / "one", seed=2, **SMALL)) == two


def test_perpetual_is_one_tick_wide_and_walks_at_the_requested_realized_vol(catalog):
    quotes = _quotes(catalog, PERP_ID)
    mids = [(float(q.bid_price) + float(q.ask_price)) / 2 for q in quotes]

    # Every 5 seconds from 05:00:00 to 07:45:00 inclusive, starting at the spot.
    assert (len(quotes), quotes[0].ts_event, quotes[-1].ts_event) == (1981, START_NS, END_NS)
    assert float(quotes[0].bid_price) == 72_000.0
    assert {float(q.ask_price) - float(q.bid_price) for q in quotes} == {0.5}
    squares = sum(math.log(b / a) ** 2 for a, b in zip(mids, mids[1:]))
    # 1,980 returns put the sampling error near 2%; a unit mistake would be off by far more.
    assert math.sqrt(squares / (1980 * 5) * SECONDS_PER_YEAR) == pytest.approx(1.2, rel=0.1)


def test_option_quotes_never_cross_and_only_far_strikes_lose_their_bid(catalog):
    without_bid = set()
    for strike in STRIKES:
        for kind in "CP":
            quotes = _quotes(catalog, f"BTC-19MAY26-{strike}-{kind}.DERIBIT")
            # Every 10 seconds from 05:00:00 to 07:45:00 inclusive.
            assert len(quotes) == 991
            for quote in quotes:
                has_bid = quote.bid_price.raw > 0
                assert quote.ask_price.raw > quote.bid_price.raw
                # A missing bid is published as price 0 with size 0, as the venue does.
                assert (float(quote.bid_size), float(quote.ask_size)) == (5.0 * has_bid, 5.0)
                if not has_bid:
                    without_bid.add(f"{strike}-{kind}")
    assert {"76000-C", "68000-P"} <= without_bid
    assert "72000-C" not in without_bid


def test_option_marks_and_greeks_are_black76_at_the_implied_vol_off_the_perpetual_mid(catalog):
    call = "BTC-19MAY26-72000-C.DERIBIT"
    mids = {
        q.ts_event: (float(q.bid_price) + float(q.ask_price)) / 2 for q in _quotes(catalog, PERP_ID)
    }
    greeks = catalog.query(OptionGreeks, identifiers=[call])

    for quote, tick in zip(_quotes(catalog, call)[::50], greeks[::50], strict=True):
        model = {"forward": mids[quote.ts_event], "strike": 72_000.0, "sigma": 0.6, "is_call": True}
        model["t_years"] = (EXPIRY_NS - quote.ts_event) / 1e9 / SECONDS_PER_YEAR
        # Premium in BTC, 2% either side of the mark, each side rounded to the tick.
        mark = black76_price(**model) / model["forward"]
        assert float(quote.bid_price) == pytest.approx(mark * 0.98, abs=0.00005 + 1e-12)
        assert float(quote.ask_price) == pytest.approx(mark * 1.02, abs=0.0001 + 1e-12)
        # As the venue ticker reports them: implied vol in percent, greeks to five decimals.
        assert (tick.ts_event, tick.mark_iv) == (quote.ts_event, 60.0)
        expected = black76_greeks(**model)
        assert (tick.underlying_price, tick.delta, tick.vega, tick.theta) == pytest.approx(
            (model["forward"], expected.delta, expected.vega, expected.theta), abs=1e-5
        )


@pytest.mark.parametrize("is_dir", [True, False])
def test_refuses_to_overwrite_anything_that_is_not_a_synthetic_catalog(tmp_path, is_dir):
    out = tmp_path / "recorded"
    kept = out / "keep.parquet" if is_dir else out
    kept.parent.mkdir(exist_ok=True)
    kept.write_bytes(b"recorded data")

    with pytest.raises(FileExistsError, match="not a synthetic catalog"):
        build_synthetic_catalog(out, **SMALL)

    assert kept.read_bytes() == b"recorded data"


@pytest.mark.parametrize(
    "bad",
    [
        {"start": "2026-05-19T07:45:00Z"},  # no time between start and end
        {"end": "2026-05-19T08:00:01Z"},  # quotes past expiry
        {"underlying_step_secs": 0},
        {"option_step_secs": -10},
    ],
)
def test_bad_time_arguments_are_refused_before_anything_is_written(tmp_path, bad):
    with pytest.raises(ValueError, match="need start < end <= expiry"):
        build_synthetic_catalog(tmp_path / "catalog", **bad)

    assert not (tmp_path / "catalog").exists()
