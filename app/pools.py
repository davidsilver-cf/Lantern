"""Pool valuation and allocation.

Each period (month or quarter) staff enter, from the custodian or manager statement,
the pool's ending valuation, the management fee and any other fees. The pool rolls
forward as

    beginning value + contributions - distributions + investment income
      + realized gain/loss + unrealized gain/loss - management fee - other fees
      = ending valuation

Staff enter income (dividends and interest) and realized gain/loss from the
statement; unrealized gain/loss is what's left once everything else is known.
Each component is allocated to the funds invested in the pool by their ownership:

- Unitized pool: contributions buy new shares at the beginning NAV per share
  (the first shares cost $10.00), and each fund owns its shares over total shares.
  Ending NAV per share = ending valuation / ending shares.
- Non-unitized pool: each period's results are shared by average daily balance
  (ADB). A fund's balance only changes on the days money comes in or goes out, so
  ADB = sum of (balance x days held at that balance) / days in the period. Money
  that arrives on a day counts for that day. Each stretch is kept as an audit trail.

Within a fund, each donor's share follows their cumulative gifts to that fund.
Every component is rounded to cents with the remainder on the largest holder, so
funds always add up to the pool and donors to their fund.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
UNIT = Decimal("0.000001")
INITIAL_NAV = Decimal("10.00")
ZERO = Decimal(0)


@dataclass(frozen=True)
class Holding:
    balance: Decimal = ZERO
    units: Decimal = ZERO


@dataclass(frozen=True)
class Flow:
    contributions: Decimal = ZERO
    distributions: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.contributions - self.distributions


@dataclass(frozen=True)
class DatedFlow:
    on: date
    amount: Decimal          # + contribution, - distribution
    label: str               # what moved, for the audit trail


@dataclass(frozen=True)
class Stretch:
    """One run of days at a constant balance: the audit trail behind an ADB."""
    start: date
    end: date
    days: int
    balance: Decimal
    event: str

    @property
    def balance_days(self) -> Decimal:
        return self.balance * self.days


@dataclass(frozen=True)
class DailyBalance:
    adb: Decimal
    period_days: int
    stretches: list[Stretch]


def average_daily_balance(opening: Decimal, flows: list[DatedFlow], start: date, end: date) -> DailyBalance:
    """ADB of one fund from start to end, both days included.

    Flows dated before start (first valuation of a pool) count from the first day.
    """
    if end < start:
        raise ValueError("The period ends before it starts")
    period_days = (end - start).days + 1
    pending = sorted(flows, key=lambda f: (f.on, f.label))
    balance, day, event = opening, start, "Opening balance"
    early = [f for f in pending if f.on <= start]
    if early:
        balance += sum((f.amount for f in early), ZERO)
        event = "; ".join(["Opening balance"] + [f.label for f in early]) if opening else "; ".join(f.label for f in early)
    later = [f for f in pending if f.on > start]
    stretches: list[Stretch] = []
    i = 0
    while i < len(later):
        on = later[i].on
        same = [f for f in later[i:] if f.on == on]
        stretches.append(Stretch(day, on - timedelta(days=1), (on - day).days, balance, event))
        balance += sum((f.amount for f in same), ZERO)
        if balance < 0:
            raise ValueError(f"The balance goes negative on {on}: a distribution exceeds the balance")
        day, event = on, "; ".join(f.label for f in same)
        i += len(same)
    stretches.append(Stretch(day, end, (end - day).days + 1, balance, event))
    total = sum((s.balance_days for s in stretches), ZERO)
    return DailyBalance((total / period_days).quantize(CENT, rounding=ROUND_HALF_UP), period_days, stretches)


@dataclass(frozen=True)
class Allocation:
    fund_id: int
    opening_balance: Decimal
    contributions: Decimal
    distributions: Decimal
    income: Decimal
    realized: Decimal
    unrealized: Decimal
    management_fee: Decimal
    other_fees: Decimal
    units_begin: Decimal
    units_new: Decimal
    units: Decimal              # ending shares
    ownership: Decimal          # fraction of the pool, 0..1
    gain: Decimal               # unrealized - fees: the net change allocated
    closing_balance: Decimal
    adb: Decimal | None = None          # average daily balance (non-unitized pools)
    result_share: Decimal | None = None  # fraction of the period's results, 0..1


@dataclass(frozen=True)
class Result:
    allocations: list[Allocation]
    opening_value: Decimal
    contributions: Decimal
    distributions: Decimal
    income: Decimal
    realized: Decimal
    unrealized: Decimal
    management_fee: Decimal
    other_fees: Decimal
    market_value: Decimal
    units_begin: Decimal | None
    units_new: Decimal | None
    total_units: Decimal | None
    unit_value_open: Decimal | None
    unit_value_close: Decimal | None
    period_start: date | None = None
    daily: dict | None = None    # fund_id -> DailyBalance, the ADB audit trail

    @property
    def net_flows(self) -> Decimal:
        return self.contributions - self.distributions

    @property
    def gain(self) -> Decimal:
        return self.income + self.realized + self.unrealized - self.management_fee - self.other_fees

    @property
    def period_return(self) -> Decimal | None:
        base = self.opening_value + self.net_flows
        return None if base <= 0 else self.gain / base


def period_start(prior_end: date | None, period_end: date, frequency: str) -> date:
    """Day after the prior valuation; for a pool's first valuation, the start of its month or quarter."""
    if prior_end:
        return prior_end + timedelta(days=1)
    months_back = 2 if frequency == "quarterly" else 0
    y, m = period_end.year, period_end.month - months_back
    if m < 1:
        y, m = y - 1, m + 12
    return date(y, m, 1)


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def _spread(total: Decimal, weights: dict[int, Decimal], total_weight: Decimal, biggest: int | None) -> dict[int, Decimal]:
    out = {f: _cents(total * w / total_weight) for f, w in weights.items()}
    if biggest is not None:
        out[biggest] += total - sum(out.values(), ZERO)
    return out


def allocate(
    opening: dict[int, Holding],
    flows: dict[int, Flow],
    market_value: Decimal,
    unitized: bool,
    management_fee: Decimal = ZERO,
    other_fees: Decimal = ZERO,
    realized: Decimal = ZERO,
    income: Decimal = ZERO,
    adb: dict[int, Decimal] | None = None,
) -> Result:
    """adb: each fund's average daily balance. When given (non-unitized pools), the
    period's income, gains and fees are shared by ADB instead of by balance."""
    if market_value < 0:
        raise ValueError("The ending valuation can't be negative")
    if management_fee < 0 or other_fees < 0:
        raise ValueError("Enter fees as positive amounts")
    fund_ids = sorted(set(opening) | set(flows))
    opening_value = sum((opening.get(f, Holding()).balance for f in fund_ids), ZERO)
    contributions = sum((flows.get(f, Flow()).contributions for f in fund_ids), ZERO)
    distributions = sum((flows.get(f, Flow()).distributions for f in fund_ids), ZERO)
    fees = management_fee + other_fees
    unrealized = market_value - opening_value - (contributions - distributions) + fees - realized - income

    nav_open = nav_close = units_begin_total = units_new_total = total_units = None
    weights: dict[int, Decimal] = {}
    units_begin: dict[int, Decimal] = {}
    units_new: dict[int, Decimal] = {}
    units: dict[int, Decimal] = {}
    if unitized:
        units_begin = {f: opening.get(f, Holding()).units for f in fund_ids}
        units_begin_total = sum(units_begin.values(), ZERO)
        nav_open = (opening_value / units_begin_total) if units_begin_total > 0 else INITIAL_NAV
        if nav_open <= 0:
            raise ValueError("The pool's beginning NAV per share is zero")
        for f in fund_ids:
            units_new[f] = (flows.get(f, Flow()).net / nav_open).quantize(UNIT, rounding=ROUND_HALF_UP)
            units[f] = units_begin[f] + units_new[f]
            if units[f] < 0:
                raise ValueError(f"Fund {f} would hold negative shares: its distributions exceed its balance")
        units_new_total = sum(units_new.values(), ZERO)
        total_units = sum(units.values(), ZERO)
        weights = dict(units)
    else:
        for f in fund_ids:
            w = opening.get(f, Holding()).balance + flows.get(f, Flow()).net
            if w < 0:
                raise ValueError(f"Fund {f} would have a negative balance: its distributions exceed its balance")
            weights[f] = w
    total_weight = sum(weights.values(), ZERO)
    if total_weight <= 0:
        if market_value > 0 or fees > 0 or realized or income:
            raise ValueError("No fund holds anything in this pool yet, so there is nothing to allocate to")
        total_weight = Decimal(1)
    if unitized and total_units:
        nav_close = market_value / total_units

    biggest = max(fund_ids, key=lambda f: (weights[f], -f)) if fund_ids else None
    use_adb = adb is not None and not unitized
    if use_adb:
        shares = {f: adb.get(f, ZERO) for f in fund_ids}
        total_share = sum(shares.values(), ZERO)
        if total_share <= 0:
            shares, total_share = weights, total_weight
        top = max(fund_ids, key=lambda f: (shares[f], -f))
        mgmt = _spread(management_fee, shares, total_share, top)
        other = _spread(other_fees, shares, total_share, top)
        real = _spread(realized, shares, total_share, top)
        inc = _spread(income, shares, total_share, top)
        unreal = _spread(unrealized, shares, total_share, top)
        closing = {f: opening.get(f, Holding()).balance + flows.get(f, Flow()).net + inc[f] + real[f]
                   + unreal[f] - mgmt[f] - other[f] for f in fund_ids}
        if any(v < 0 for v in closing.values()):
            raise ValueError("A fund's share of this period's losses is more than its balance")
    else:
        closing = _spread(market_value, weights, total_weight, biggest)
        mgmt = _spread(management_fee, weights, total_weight, biggest)
        other = _spread(other_fees, weights, total_weight, biggest)
        real = _spread(realized, weights, total_weight, biggest)
        inc = _spread(income, weights, total_weight, biggest)

    allocations = []
    for f in fund_ids:
        o = opening.get(f, Holding())
        fl = flows.get(f, Flow())
        gain = closing[f] - o.balance - fl.net
        allocations.append(Allocation(
            fund_id=f,
            opening_balance=o.balance,
            contributions=fl.contributions,
            distributions=fl.distributions,
            income=inc[f],
            realized=real[f],
            unrealized=gain + mgmt[f] + other[f] - real[f] - inc[f],
            management_fee=mgmt[f],
            other_fees=other[f],
            units_begin=units_begin.get(f, ZERO),
            units_new=units_new.get(f, ZERO),
            units=units.get(f, ZERO),
            ownership=(closing[f] / market_value if use_adb and market_value > 0 else weights[f] / total_weight),
            gain=gain,
            closing_balance=closing[f],
            adb=adb.get(f, ZERO) if use_adb else None,
            result_share=(shares[f] / total_share) if use_adb else weights[f] / total_weight,
        ))
    return Result(
        allocations=allocations,
        opening_value=opening_value,
        contributions=contributions,
        distributions=distributions,
        income=income,
        realized=realized,
        unrealized=unrealized,
        management_fee=management_fee,
        other_fees=other_fees,
        market_value=market_value,
        units_begin=units_begin_total,
        units_new=units_new_total,
        total_units=total_units,
        unit_value_open=nav_open,
        unit_value_close=nav_close,
    )


def donor_shares(fund_value: Decimal, gain: Decimal, gifts_by_donor: dict[int, Decimal]) -> dict[int, tuple[Decimal, Decimal, Decimal]]:
    """Split a fund's closing value and net change among donors by cumulative gifts.

    Returns donor_id -> (share fraction, allocated change, value). Rounding remainders
    go to the largest donor so the donors add up to the fund.
    """
    total = sum(gifts_by_donor.values(), ZERO)
    if total <= 0:
        return {}
    donors = sorted(gifts_by_donor)
    out = {d: [gifts_by_donor[d] / total, ZERO, ZERO] for d in donors}
    for d in donors:
        out[d][1] = _cents(gain * out[d][0])
        out[d][2] = _cents(fund_value * out[d][0])
    biggest = max(donors, key=lambda d: (gifts_by_donor[d], -d))
    out[biggest][1] += gain - sum(v[1] for v in out.values())
    out[biggest][2] += fund_value - sum(v[2] for v in out.values())
    return {d: tuple(v) for d, v in out.items()}


def donor_units(lines: list[dict], gifts: list[dict]) -> list[dict[int, Decimal]]:
    """The shares each donor's gifts hold in a unitized pool, after each of a fund's valuations in turn.

    A gift buys shares at its period's beginning NAV, and a distribution takes shares from everyone
    holding them then, in proportion. So a gift never pays for spending from before it came in.
    lines: the fund's pool_allocation rows, oldest first, with valuation_id and unit_value_begin.
    gifts: donor_id, valuation_id (the one they bought in at) and units.
    """
    held: dict[int, Decimal] = {}
    out = []
    for a in lines:
        for g in gifts:
            if g["valuation_id"] == a["valuation_id"]:
                held[g["donor_id"]] = held.get(g["donor_id"], ZERO) + (g["units"] or ZERO)
        if a["distributions"] and a["unit_value_begin"]:
            before = a["units"] + a["distributions"] / a["unit_value_begin"]
            held = {d: u * a["units"] / before for d, u in held.items()} if before > 0 else held
        out.append(dict(held))
    return out


@dataclass(frozen=True)
class FundPeriod:
    """One fund's line in one valuation, plus the gifts each donor made in that period."""
    opening: Decimal
    contributions: Decimal
    distributions: Decimal
    closing: Decimal
    gain: Decimal
    gifts: dict[int, Decimal]
    # For average-daily-balance pools: each donor's gifts in the period by date, and the period's days.
    dated: dict[int, list[tuple[date, Decimal]]] | None = None
    start: date | None = None
    end: date | None = None


def fund_ownership(periods: list[FundPeriod]) -> dict[int, tuple[Decimal, Decimal, Decimal]]:
    """Roll each donor's percent ownership of a fund forward through its valuations.

    Each period a donor's stake is their value at the last valuation plus their gifts
    in the period; distributions reduce every stake in proportion. The fund's ending
    value and net change are split by those stakes. When a period carries dated gifts
    and its dates (average-daily-balance pools), the net change is split by each
    donor's average daily balance instead, so a gift counts from the day it arrived.
    Returns donor_id -> (ownership, net change, value) for the last period.
    """
    series = ownership_series(periods)
    return series[-1] if series else {}


def ownership_series(periods: list[FundPeriod]) -> list[dict[int, tuple[Decimal, Decimal, Decimal]]]:
    """fund_ownership for every period in turn: one donor_id -> (ownership, net change, value) per period."""
    values: dict[int, Decimal] = {}
    out: list[dict[int, tuple[Decimal, Decimal, Decimal]]] = []
    for p in periods:
        stakes = {d: values.get(d, ZERO) + p.gifts.get(d, ZERO) for d in set(values) | set(p.gifts)}
        before = p.opening + p.contributions
        if before > 0 and p.distributions:
            scale = (before - p.distributions) / before
            stakes = {d: s * scale for d, s in stakes.items()}
        stakes = {d: s for d, s in stakes.items() if s > 0}
        if p.dated is not None and p.start and p.end and stakes:
            result = _donor_adb_split(p, values, stakes)
        else:
            result = donor_shares(p.closing, p.gain, stakes)
        values = {d: v[2] for d, v in result.items()}
        out.append(result)
    return out


def _donor_adb_split(p: FundPeriod, values: dict[int, Decimal], stakes: dict[int, Decimal]):
    """Split one period's net change among donors by average daily balance."""
    before = p.opening + p.contributions
    scale = (before - p.distributions) / before if before > 0 and p.distributions else Decimal(1)
    adb = {}
    for d in stakes:
        flows = [DatedFlow(on, amt * scale, "gift") for on, amt in (p.dated or {}).get(d, [])]
        adb[d] = average_daily_balance(values.get(d, ZERO) * scale, flows, p.start, p.end).adb
    total = sum(adb.values(), ZERO)
    if total <= 0:
        return donor_shares(p.closing, p.gain, stakes)
    donors = sorted(stakes)
    biggest = max(donors, key=lambda d: (adb[d], -d))
    gains = {d: _cents(p.gain * adb[d] / total) for d in donors}
    gains[biggest] += p.gain - sum(gains.values(), ZERO)
    vals = {d: _cents(stakes[d] + gains[d]) for d in donors}
    vals[biggest] += p.closing - sum(vals.values(), ZERO)
    return {d: (vals[d] / p.closing if p.closing else ZERO, gains[d], vals[d]) for d in donors}
