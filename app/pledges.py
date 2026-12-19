"""Pledge schedules and present value.

Pledges due within a year of the pledge date stay at face value. Installments due
later are discounted to present value (ASC 958-310) at a risk-adjusted rate fixed
when the pledge is made; the discount unwinds into contribution revenue over time.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
MONTHS = {"monthly": 1, "quarterly": 3, "annual": 12}


@dataclass(frozen=True)
class Installment:
    seq: int
    due_date: date
    amount: Decimal
    present_value: Decimal


def add_months(d: date, months: int) -> date:
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def split_amount(total: Decimal, count: int) -> list[Decimal]:
    """Equal installments in cents; the last one takes the rounding remainder."""
    base = (total / count).quantize(CENT, rounding=ROUND_HALF_UP)
    amounts = [base] * (count - 1)
    amounts.append(total - base * (count - 1))
    return amounts


def schedule(
    total: Decimal,
    installments: int,
    frequency: str,
    first_due: date,
    pledge_date: date,
    rate: Decimal,
) -> list[Installment]:
    if frequency not in MONTHS:
        raise ValueError(f"Unknown frequency {frequency!r}")
    if installments < 1:
        raise ValueError("A pledge needs at least one installment")
    if total <= 0:
        raise ValueError("The pledge amount must be positive")
    if rate < 0:
        raise ValueError("The discount rate cannot be negative")
    rows = []
    for i, amount in enumerate(split_amount(total, installments)):
        due = add_months(first_due, i * MONTHS[frequency])
        years = Decimal((due - pledge_date).days) / Decimal(365)
        if years <= 1 or rate == 0:
            pv = amount
        else:
            factor = (Decimal(1) + rate) ** years
            pv = (amount / factor).quantize(CENT, rounding=ROUND_HALF_UP)
        rows.append(Installment(i + 1, due, amount, pv))
    return rows


def present_value(rows: list[Installment]) -> Decimal:
    return sum((r.present_value for r in rows), Decimal("0.00"))
