from datetime import date
from decimal import Decimal

import pytest

from app.pledges import add_months, present_value, schedule, split_amount


def test_split_amount_puts_rounding_on_last():
    assert split_amount(Decimal("100.00"), 3) == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]


def test_add_months_clamps_day():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)


def test_within_a_year_stays_at_face_value():
    rows = schedule(Decimal("12000"), 4, "quarterly", date(2026, 10, 15), date(2026, 10, 1), Decimal("0.05"))
    assert [r.present_value for r in rows] == [r.amount for r in rows]
    assert present_value(rows) == Decimal("12000")


def test_long_installments_are_discounted():
    rows = schedule(Decimal("500000"), 5, "annual", date(2026, 12, 15), date(2026, 12, 1), Decimal("0.04"))
    assert rows[0].present_value == Decimal("100000.00")
    assert all(r.present_value < r.amount for r in rows[1:])
    assert rows[1].present_value > rows[4].present_value
    assert present_value(rows) == Decimal("462415.24")


def test_zero_rate_means_no_discount():
    rows = schedule(Decimal("90000"), 3, "annual", date(2027, 1, 1), date(2026, 1, 1), Decimal("0"))
    assert present_value(rows) == Decimal("90000")


@pytest.mark.parametrize("args", [
    (Decimal("0"), 3, "annual"), (Decimal("10"), 0, "annual"), (Decimal("10"), 3, "weekly"),
])
def test_bad_input_is_rejected(args):
    total, count, freq = args
    with pytest.raises(ValueError):
        schedule(total, count, freq, date(2026, 1, 1), date(2026, 1, 1), Decimal("0.04"))
