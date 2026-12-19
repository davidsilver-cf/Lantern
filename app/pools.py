"""Pool valuation and allocation.

Each period (month or quarter) staff enter the pool's market value. The change in
value is allocated to the funds invested in the pool by their ownership:

- Unitized pool: new money buys units at the opening value per unit, and each fund
  owns units / total units. The closing value per unit is market value / total units.
- Non-unitized pool: each fund owns (opening balance + net new money) / pool total.

Within a fund, each donor's share follows their cumulative gifts to that fund.
Amounts are rounded to cents; the rounding remainder goes to the largest holder so
the funds always add up to the market value.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
UNIT = Decimal("0.000001")
INITIAL_UNIT_VALUE = Decimal("10.00")


@dataclass(frozen=True)
class Holding:
    balance: Decimal = Decimal(0)
    units: Decimal = Decimal(0)


@dataclass(frozen=True)
class Flow:
    contributions: Decimal = Decimal(0)
    distributions: Decimal = Decimal(0)

    @property
    def net(self) -> Decimal:
        return self.contributions - self.distributions


@dataclass(frozen=True)
class Allocation:
    fund_id: int
    opening_balance: Decimal
    contributions: Decimal
    distributions: Decimal
    units: Decimal
    ownership: Decimal          # fraction of the pool, 0..1
    gain: Decimal               # change in value allocated to the fund
    closing_balance: Decimal


@dataclass(frozen=True)
class Result:
    allocations: list[Allocation]
    opening_value: Decimal
    net_flows: Decimal
    market_value: Decimal
    gain: Decimal
    unit_value_open: Decimal | None
    unit_value_close: Decimal | None
    total_units: Decimal | None

    @property
    def period_return(self) -> Decimal | None:
        base = self.opening_value + self.net_flows
        return None if base <= 0 else self.gain / base


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def allocate(
    opening: dict[int, Holding],
    flows: dict[int, Flow],
    market_value: Decimal,
    unitized: bool,
) -> Result:
    if market_value < 0:
        raise ValueError("Market value can't be negative")
    fund_ids = sorted(set(opening) | set(flows))
    opening_value = sum((opening.get(f, Holding()).balance for f in fund_ids), Decimal(0))
    net_flows = sum((flows.get(f, Flow()).net for f in fund_ids), Decimal(0))

    unit_open = unit_close = total_units = None
    weights: dict[int, Decimal] = {}
    units: dict[int, Decimal] = {}
    if unitized:
        old_units = sum((opening.get(f, Holding()).units for f in fund_ids), Decimal(0))
        unit_open = (opening_value / old_units) if old_units > 0 else INITIAL_UNIT_VALUE
        if unit_open <= 0:
            raise ValueError("The pool's opening value per unit is zero")
        for f in fund_ids:
            held = opening.get(f, Holding()).units
            bought = flows.get(f, Flow()).net / unit_open
            units[f] = (held + bought).quantize(UNIT, rounding=ROUND_HALF_UP)
            if units[f] < 0:
                raise ValueError(f"Fund {f} would hold negative units: its distributions exceed its balance")
        total_units = sum(units.values(), Decimal(0))
        weights = dict(units)
    else:
        for f in fund_ids:
            w = opening.get(f, Holding()).balance + flows.get(f, Flow()).net
            if w < 0:
                raise ValueError(f"Fund {f} would have a negative balance: its distributions exceed its balance")
            weights[f] = w
    total_weight = sum(weights.values(), Decimal(0))
    if total_weight <= 0:
        if market_value > 0:
            raise ValueError("No fund holds anything in this pool yet, so there is nothing to allocate to")
        total_weight = Decimal(1)
    if unitized and total_units:
        unit_close = market_value / total_units

    closing = {f: _cents(market_value * weights[f] / total_weight) for f in fund_ids}
    remainder = market_value - sum(closing.values(), Decimal(0))
    if fund_ids and remainder:
        biggest = max(fund_ids, key=lambda f: (weights[f], -f))
        closing[biggest] += remainder

    allocations = []
    for f in fund_ids:
        o = opening.get(f, Holding())
        fl = flows.get(f, Flow())
        allocations.append(Allocation(
            fund_id=f,
            opening_balance=o.balance,
            contributions=fl.contributions,
            distributions=fl.distributions,
            units=units.get(f, Decimal(0)),
            ownership=weights[f] / total_weight,
            gain=closing[f] - o.balance - fl.net,
            closing_balance=closing[f],
        ))
    return Result(
        allocations=allocations,
        opening_value=opening_value,
        net_flows=net_flows,
        market_value=market_value,
        gain=market_value - opening_value - net_flows,
        unit_value_open=unit_open,
        unit_value_close=unit_close,
        total_units=total_units,
    )


def donor_shares(fund_value: Decimal, gain: Decimal, gifts_by_donor: dict[int, Decimal]) -> dict[int, tuple[Decimal, Decimal, Decimal]]:
    """Split a fund's closing value and gain among donors by cumulative gifts.

    Returns donor_id -> (share fraction, allocated gain, value). Rounding remainders go
    to the largest donor so the donors add up to the fund.
    """
    total = sum(gifts_by_donor.values(), Decimal(0))
    if total <= 0:
        return {}
    out = {}
    donors = sorted(gifts_by_donor)
    for d in donors:
        share = gifts_by_donor[d] / total
        out[d] = [share, _cents(gain * share), _cents(fund_value * share)]
    biggest = max(donors, key=lambda d: (gifts_by_donor[d], -d))
    out[biggest][1] += gain - sum(v[1] for v in out.values())
    out[biggest][2] += fund_value - sum(v[2] for v in out.values())
    return {d: tuple(v) for d, v in out.items()}
