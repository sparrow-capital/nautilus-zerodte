"""Deribit as a backtest venue: its option fee schedule, a no-maker fill model, an instrument fix.

The numbers are not here. The flat fee per contract is read from the instrument and the premium
cap from the profile; the fee math itself is `costs.capped_fee_per_contract`, shared with the
strategy's edge gate (T7).
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.backtest.config import (
    BacktestVenueConfig,
    FeeModelConfig,
    ImportableFeeModelConfig,
    ImportableFillModelConfig,
)
from nautilus_trader.backtest.models import FeeModel, FillModel, MakerTakerFeeModel
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.enums import BookType, InstrumentClass, LiquiditySide
from nautilus_trader.model.instruments import CryptoOption, Instrument
from nautilus_trader.model.objects import Money

from nautilus_zerodte.config import AppConfig
from nautilus_zerodte.costs import capped_fee_per_contract

VENUE = "DERIBIT"

# Fixed, and always passed: a FillModel built without a seed reseeds Python's global RNG.
FILL_MODEL_SEED = 42


class CappedOptionFeeModelConfig(FeeModelConfig, frozen=True):
    # Largest fraction of the premium the fee may take, as a decimal string ("0.125").
    premium_cap_rate: str


class CappedOptionFeeModel(FeeModel):
    """Options pay a flat fee per contract, capped at a fraction of the premium.

    Everything that is not an option pays the engine's maker/taker rate on notional.
    """

    def __init__(self, config: CappedOptionFeeModelConfig) -> None:
        self._cap_rate = Decimal(config.premium_cap_rate)
        self._maker_taker = MakerTakerFeeModel()

    # The engine calls this with exactly these keyword names.
    def get_commission(self, order, fill_qty, fill_px, instrument) -> Money:
        if instrument.instrument_class != InstrumentClass.OPTION:
            return self._maker_taker.get_commission(order, fill_qty, fill_px, instrument)

        # The flat fee is in units of the underlying and the cap is a fraction of the premium.
        # The two only compare when the premium is quoted in the underlying. A USDC-quoted
        # option would need an index price to convert the flat fee; refuse rather than guess.
        settlement = instrument.get_settlement_currency()
        if not (
            isinstance(instrument, CryptoOption)
            and instrument.quote_currency == instrument.underlying == settlement
        ):
            msg = f"no fee schedule for {instrument.id}: not quoted and settled in its underlying"
            raise ValueError(msg)

        if order.liquidity_side == LiquiditySide.MAKER:
            flat_fee = instrument.maker_fee
        elif order.liquidity_side == LiquiditySide.TAKER:
            flat_fee = instrument.taker_fee
        else:
            msg = f"fill on {instrument.id} has no liquidity side"
            raise ValueError(msg)

        per_contract = capped_fee_per_contract(
            premium=fill_px.as_decimal(), flat_fee=Decimal(flat_fee), cap_rate=self._cap_rate
        )
        fee = fill_qty.as_decimal() * instrument.multiplier.as_decimal() * per_contract
        return Money(fee, settlement)


class NoMakerFillModel(FillModel):
    """Never fills a resting order (T9: no maker fills without a queue model).

    `prob_fill_on_limit=0.0` does not do this on a quote-only book: a resting limit still fills
    when the opposite quote crosses it. Handing the engine an empty book for maker orders does.
    Takers get None, which means the engine's own logic against the real book.
    """

    def get_orderbook_for_fill_simulation(self, instrument, order, best_bid, best_ask):
        if order.liquidity_side == LiquiditySide.MAKER:
            return OrderBook(instrument.id, BookType.L1_MBP)
        return None


def linearize_option(instrument: Instrument) -> Instrument:
    """Return a premium-quoted option with `is_inverse` cleared; anything else unchanged.

    The adapter marks BTC options inverse. The engine then prices them like an inverse future,
    PnL = qty * (1/open - 1/close), which is wrong for a premium quoted in BTC per contract,
    where PnL is linear in price. Recorded catalogs hold the adapter's instruments, so this is
    applied when a backtest loads them, not when they are written.
    """
    if not isinstance(instrument, CryptoOption) or not instrument.is_inverse:
        return instrument
    return CryptoOption.from_dict({**CryptoOption.to_dict(instrument), "is_inverse": False})


def backtest_venue_config(config: AppConfig) -> BacktestVenueConfig:
    """The only venue setup found to account correctly for these instruments.

    NETTING and MARGIN with no base currency and balances in the settlement currency: HEDGING,
    CASH and USD balances each break the accounting. `liquidity_consumption` caps an IOC limit
    at the displayed size (T9).
    """
    return BacktestVenueConfig(
        name=VENUE,
        oms_type="NETTING",
        account_type="MARGIN",
        base_currency=None,
        starting_balances=list(config.backtest.starting_balances),
        book_type="L1_MBP",
        liquidity_consumption=True,
        fee_model=ImportableFeeModelConfig(
            fee_model_path=f"{__name__}:CappedOptionFeeModel",
            config_path=f"{__name__}:CappedOptionFeeModelConfig",
            config={"premium_cap_rate": str(config.fees.option_premium_cap_rate)},
        ),
        fill_model=ImportableFillModelConfig(
            fill_model_path=f"{__name__}:NoMakerFillModel",
            config_path="nautilus_trader.backtest.config:FillModelConfig",
            config={
                "prob_fill_on_limit": 0.0,
                "prob_slippage": 0.0,
                "random_seed": FILL_MODEL_SEED,
            },
        ),
    )
