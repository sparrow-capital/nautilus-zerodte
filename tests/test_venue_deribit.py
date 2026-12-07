"""The Deribit venue's fee schedule and inverse-flag fix. Fills are in test_node_backtest.py."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.backtest.config import FeeModelFactory
from nautilus_trader.backtest.models import MakerTakerFeeModel
from nautilus_trader.model.currencies import BTC
from nautilus_trader.model.enums import LiquiditySide, OrderSide
from nautilus_trader.model.instruments import CryptoOption
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from nautilus_zerodte.costs import capped_fee_per_contract
from nautilus_zerodte.synthetic import synthetic_option, synthetic_perp
from nautilus_zerodte.venues.deribit import backtest_venue_config, linearize_option

# The instruments as the live adapter defines them.
OPTION = synthetic_option(72_000, is_call=True, expiry_ns=1_779_177_600 * 10**9, activation_ns=0)
PERP = synthetic_perp()
# `Order.liquidity_side` cannot be set from Python, and the option branch reads nothing else.
TAKER = SimpleNamespace(liquidity_side=LiquiditySide.TAKER)
MAKER = SimpleNamespace(liquidity_side=LiquiditySide.MAKER)
NO_SIDE = SimpleNamespace(liquidity_side=LiquiditySide.NO_LIQUIDITY_SIDE)


def _option(**changes: str) -> CryptoOption:
    return CryptoOption.from_dict({**CryptoOption.to_dict(OPTION), **changes})


def _fee(config, qty: str, premium: str, *, order=TAKER, instrument=OPTION):
    # Through the factory, as the engine builds it: this also checks the importable paths.
    model = FeeModelFactory.create(backtest_venue_config(config).fee_model)
    return model.get_commission(order, Quantity.from_str(qty), Price.from_str(premium), instrument)


def test_option_fee_is_per_contract_at_the_instrument_fee_for_the_fill_liquidity_side(app_config):
    cheap_maker = _option(maker_fee="0.0001")
    maker = _fee(app_config, "1.0", "0.0100", order=MAKER, instrument=cheap_maker)
    taker = _fee(app_config, "1.0", "0.0100", order=TAKER, instrument=cheap_maker)
    capped = _fee(app_config, "0.1", "0.0010")

    assert (maker.as_decimal(), taker.as_decimal()) == (Decimal("0.0001"), Decimal("0.0003"))
    # By hand: a tenth of a contract at 12.5% of the premium, in the settlement currency.
    assert (capped.as_decimal(), capped.currency) == (Decimal("0.0000125"), BTC)


@pytest.mark.parametrize(
    ("order", "instrument", "match"),
    [
        (NO_SIDE, OPTION, "no liquidity side"),
        # Premium and settlement outside the underlying: the flat fee would need an index price.
        (TAKER, _option(quote_currency="USDC", settlement_currency="USDC"), "no fee schedule"),
    ],
)
def test_option_fee_is_refused_rather_than_guessed(app_config, order, instrument, match):
    with pytest.raises(ValueError, match=match):
        _fee(app_config, "1.0", "0.0100", order=order, instrument=instrument)


def test_fee_model_charges_what_the_shared_cost_function_predicts(app_config):
    # T7 trip test: the venue's charge and the gate's prediction are the same function.
    flat_fee, cap_rate = OPTION.taker_fee, app_config.fees.option_premium_cap_rate
    for premium in ("0.0001", "0.0010", "0.0024", "0.0100", "0.2500"):
        for qty in ("0.1", "1.0", "12.3"):
            charged = _fee(app_config, qty, premium).as_decimal()

            assert charged == Decimal(qty) * capped_fee_per_contract(
                premium=Decimal(premium), flat_fee=flat_fee, cap_rate=Decimal(str(cap_rate))
            )
            # The gate works in floats.
            predicted = float(qty) * capped_fee_per_contract(
                premium=float(premium), flat_fee=float(flat_fee), cap_rate=cap_rate
            )
            assert float(charged) == pytest.approx(predicted, abs=1e-12)


def test_venue_takes_the_fee_cap_and_the_starting_balances_from_the_profile(app_config):
    fees = app_config.fees.model_copy(update={"option_premium_cap_rate": 0.5})
    backtest = app_config.backtest.model_copy(update={"starting_balances": ["3 BTC"]})
    changed = app_config.model_copy(update={"fees": fees, "backtest": backtest})

    assert backtest_venue_config(changed).starting_balances == ["3 BTC"]
    # Half of a 0.0004 premium, where the committed 12.5% would charge 0.00005.
    assert _fee(changed, "1.0", "0.0004").as_decimal() == Decimal("0.0002")


def test_perpetual_fee_is_the_engine_maker_taker_fee_on_notional(app_config):
    qty, price = Quantity.from_int(72_000), Price.from_str("72000.0")
    order = TestExecStubs.market_order(instrument=PERP, order_side=OrderSide.BUY, quantity=qty)
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(TestEventStubs.order_accepted(order))
    taker = LiquiditySide.TAKER
    order.apply(TestEventStubs.order_filled(order, PERP, last_px=price, liquidity_side=taker))

    fee = _fee(app_config, "72000", "72000.0", order=order, instrument=PERP)

    assert fee == MakerTakerFeeModel().get_commission(order, qty, price, PERP)
    # 72,000 USD at 72,000 is 1 BTC of notional, at the 0.035% taker rate.
    assert (fee.as_decimal(), fee.currency) == (Decimal("0.00035"), BTC)


def test_linearize_option_clears_the_inverse_flag_and_nothing_else(app_config):
    fixed = linearize_option(OPTION)

    assert OPTION.is_inverse
    assert CryptoOption.to_dict(fixed) == {**CryptoOption.to_dict(OPTION), "is_inverse": False}
    # Idempotent, the perpetual is left alone, and the fee does not depend on the flag.
    assert linearize_option(fixed) is fixed
    assert linearize_option(PERP) is PERP
    assert _fee(app_config, "1.0", "0.0010", instrument=fixed) == _fee(app_config, "1.0", "0.0010")
