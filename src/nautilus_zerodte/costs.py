"""Fee math shared by the pre-trade edge gate and the backtest venue fee model.

T7: one function, so the cost the gate predicts and the cost the venue charges cannot drift.
The schedule shape is "a flat fee per contract, capped at a fraction of the premium". The
numbers (flat fee, cap) come from the instrument and from config, never from here.
"""

from __future__ import annotations

from decimal import Decimal


def capped_fee_per_contract[N: (float, Decimal)](*, premium: N, flat_fee: N, cap_rate: N) -> N:
    """Fee for one contract, in the premium's currency.

    `flat_fee` is the uncapped fee per contract, `cap_rate` the largest fraction of the premium
    the fee may take. Works on float (gate) and Decimal (venue model) alike; do not mix them.
    """
    return min(flat_fee, cap_rate * premium)
