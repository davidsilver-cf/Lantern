"""Spending policy: a rate applied to the fund's average value over a window of period-ends.

A policy is
- rate: the spend rate, for example 4.5%
- periods and unit: how many quarter-ends or month-ends the average covers, for example 12 quarters
- lag_months: the delay. The window normally ends on the last day of the prior fiscal year. With a delay, it
  ends that many months earlier. A June 30 fiscal year with a 6-month delay averages through December 31.

The fiscal year end month is set once for the organization.

Two more parts of a policy:
- Underwater rule. A donor-restricted fund (permanent or term) is underwater when its value at the
  prior fiscal year end is below its historic gift value: the total donors gave to it. The rule says
  what happens then: spend as usual, pause spending, or spend at a lower rate.
- Admin fee. A percent of the same average value that goes to the operating fund. Included means the
  fee comes out of the spending amount; added means it is charged on top. Operating funds pay no fee.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

UNITS = {"quarter": "Quarters", "month": "Months"}
UNDERWATER_RULES = {"spend": "Spend as usual", "pause": "Pause spending", "reduce": "Spend at a lower rate"}
FEE_MODES = {"included": "Included in the spend rate", "added": "Added on top of the spend rate"}
UNDERWATER_RESTRICTIONS = ("permanent", "temporary")
CENT = Decimal("0.01")
MONTHS = list(calendar.month_name)[1:]


def month_end(year: int, month: int) -> date:
    while month < 1:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return date(year, month, calendar.monthrange(year, month)[1])


def add_months(d: date, months: int) -> date:
    """The month-end that is `months` away from d's month."""
    return month_end(d.year, d.month + months)


@dataclass
class Policy:
    rate: Decimal
    periods: int
    unit: str  # quarter | month
    lag_months: int = 0
    underwater: str = "spend"            # spend | pause | reduce
    underwater_rate: Decimal | None = None
    fee_rate: Decimal = Decimal(0)
    fee_mode: str = "included"           # included | added

    @property
    def step(self) -> int:
        return 3 if self.unit == "quarter" else 1

    def describe(self, fy_end_month: int) -> str:
        unit = "quarter" if self.unit == "quarter" else "month"
        base = ("the fund's value at the end of the window" if self.periods == 1
                else f"the average of the fund's value at the last {self.periods} {unit}-ends")
        end = MONTHS[fy_end_month - 1]
        if self.lag_months:
            when = (f"The window ends {self.lag_months} month{'s' if self.lag_months != 1 else ''} before the "
                    f"prior fiscal year end ({end}).")
        else:
            when = f"The window ends on the prior fiscal year end ({end})."
        text = f"Spend {self.rate * 100:.2f}% of {base}. {when}"
        if self.fee_rate:
            how = "out of that amount" if self.fee_mode == "included" else "on top of that amount"
            text += f" An admin fee of {self.fee_rate * 100:.2f}% of the same average goes to the operating fund, {how}."
        if self.underwater == "pause":
            text += " If the fund is underwater, spending pauses."
        elif self.underwater == "reduce" and self.underwater_rate is not None:
            text += f" If the fund is underwater, it spends {self.underwater_rate * 100:.2f}% instead."
        return text


def fiscal_year(today: date, fy_end_month: int) -> tuple[date, date]:
    """The fiscal year containing today: (first day, last day)."""
    end = month_end(today.year, fy_end_month)
    if end < today:
        end = month_end(today.year + 1, fy_end_month)
    prior_end = add_months(end, -12)
    return date.fromordinal(prior_end.toordinal() + 1), end


def window(policy: Policy, fy_start: date) -> list[date]:
    """Period-end dates the average covers, oldest first."""
    last = add_months(date.fromordinal(fy_start.toordinal() - 1), -policy.lag_months)
    if policy.unit == "quarter":
        # Snap to a calendar quarter-end on or before the window end.
        while last.month % 3:
            last = add_months(last, -1)
    return [add_months(last, -policy.step * k) for k in reversed(range(policy.periods))]


@dataclass
class Result:
    fy_start: date
    fy_end: date
    rows: list[tuple[date, Decimal | None]] = field(default_factory=list)
    average: Decimal | None = None
    base_amount: Decimal | None = None      # rate x average, before the underwater rule and the fee
    amount: Decimal | None = None           # what the fund may spend on its purpose
    fee: Decimal = Decimal(0)               # to the operating fund
    total_draw: Decimal | None = None       # amount + fee: what leaves the fund
    underwater: bool | None = None          # None when the test doesn't apply or can't be run
    test_date: date | None = None
    test_value: Decimal | None = None
    historic_value: Decimal | None = None
    note: str | None = None

    @property
    def shortfall(self) -> Decimal | None:
        if self.underwater and self.test_value is not None and self.historic_value is not None:
            return self.historic_value - self.test_value
        return None

    @property
    def missing(self) -> int:
        return sum(1 for _, v in self.rows if v is None)


def value_on(history: list[tuple[date, Decimal]], d: date) -> Decimal | None:
    """The fund's value on d: the latest valuation on or before d. None before the first valuation."""
    found = None
    for when, value in history:
        if when <= d:
            found = value
        else:
            break
    return found


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def compute(policy: Policy, history: list[tuple[date, Decimal]], fy_start: date, fy_end: date,
            gifts: list[tuple[date, Decimal]] | None = None, restriction: str | None = None,
            is_operating: bool = False) -> Result:
    """Spendable amount for a fiscal year. Period-ends before the fund was first valued are left out of the average.

    gifts: (date, amount) of every gift to the fund, for the historic gift value of the underwater test.
    """
    history = sorted(history)
    res = Result(fy_start, fy_end)
    for d in window(policy, fy_start):
        res.rows.append((d, value_on(history, d)))
    values = [v for _, v in res.rows if v is not None]
    if not values:
        return res
    res.average = _cents(sum(values, Decimal(0)) / len(values))
    res.base_amount = _cents(res.average * policy.rate)

    # Underwater test at the prior fiscal year end.
    rate = policy.rate
    if restriction in UNDERWATER_RESTRICTIONS and gifts is not None:
        res.test_date = date.fromordinal(fy_start.toordinal() - 1)
        res.test_value = value_on(history, res.test_date)
        res.historic_value = sum((a for d, a in gifts if d <= res.test_date), Decimal(0))
        if res.test_value is None:
            res.note = "Not valued by the prior fiscal year end, so the underwater test can't run yet."
        else:
            res.underwater = res.test_value < res.historic_value
    if res.underwater:
        if policy.underwater == "pause":
            rate = Decimal(0)
        elif policy.underwater == "reduce" and policy.underwater_rate is not None:
            rate = min(policy.underwater_rate, policy.rate)
    spend = _cents(res.average * rate)

    fee = Decimal(0)
    if policy.fee_rate and not is_operating and not (res.underwater and policy.underwater == "pause"):
        fee = _cents(res.average * policy.fee_rate)
    if policy.fee_mode == "included":
        fee = min(fee, spend)
        res.amount, res.fee, res.total_draw = spend - fee, fee, spend
    else:
        res.amount, res.fee, res.total_draw = spend, fee, spend + fee
    return res
