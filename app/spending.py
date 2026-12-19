"""Spending policy: a rate applied to the fund's average value over a window of period-ends.

A policy is
- rate: the spend rate, for example 4.5%
- periods and unit: how many quarter-ends or month-ends the average covers, for example 12 quarters
- lag_months: the delay. The window normally ends on the last day of the prior fiscal year. With a delay, it
  ends that many months earlier. A June 30 fiscal year with a 6-month delay averages through December 31.

The fiscal year end month is set once for the organization.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

UNITS = {"quarter": "Quarters", "month": "Months"}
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
        return f"Spend {self.rate * 100:.2f}% of {base}. {when}"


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
    amount: Decimal | None = None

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


def compute(policy: Policy, history: list[tuple[date, Decimal]], fy_start: date, fy_end: date) -> Result:
    """Spendable amount for a fiscal year. Period-ends before the fund was first valued are left out of the average."""
    history = sorted(history)
    res = Result(fy_start, fy_end)
    for d in window(policy, fy_start):
        res.rows.append((d, value_on(history, d)))
    values = [v for _, v in res.rows if v is not None]
    if values:
        res.average = (sum(values, Decimal(0)) / len(values)).quantize(Decimal("0.01"))
        res.amount = (res.average * policy.rate).quantize(Decimal("0.01"))
    return res
