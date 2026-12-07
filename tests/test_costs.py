"""The one fee function shared by the edge gate (float) and the venue fee model (Decimal)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from nautilus_zerodte.costs import capped_fee_per_contract

FLAT, CAP_RATE = "0.0003", "0.125"  # the cap and the flat fee meet at a premium of 0.0024


@pytest.mark.parametrize(
    ("premium", "expected"),
    [
        ("0", "0"),  # a worthless option pays no fee
        ("0.0004", "0.00005"),  # a cheap one pays the capped fraction of its premium
        ("0.0023", "0.0002875"),
        ("0.0024", "0.0003"),
        ("0.0025", "0.0003"),
        ("0.05", "0.0003"),  # an expensive one pays the flat fee
    ],
)
def test_fee_is_flat_and_capped_at_a_fraction_of_the_premium(premium: str, expected: str) -> None:
    exact = capped_fee_per_contract(
        premium=Decimal(premium), flat_fee=Decimal(FLAT), cap_rate=Decimal(CAP_RATE)
    )
    assert isinstance(exact, Decimal)
    assert exact == Decimal(expected)
    # T7: the cost the gate predicts (float) is the cost the venue charges (Decimal).
    predicted = capped_fee_per_contract(
        premium=float(premium), flat_fee=float(FLAT), cap_rate=float(CAP_RATE)
    )
    assert predicted == pytest.approx(float(expected), rel=1e-12)


def test_mixing_float_and_decimal_raises_rather_than_guessing() -> None:
    with pytest.raises(TypeError):
        capped_fee_per_contract(premium=0.0004, flat_fee=Decimal(FLAT), cap_rate=Decimal(CAP_RATE))
