"""Spending policy: fiscal years, the averaging window with a delay, and the spendable amount."""

from datetime import date
from decimal import Decimal as D

from app.spending import Policy, compute, fiscal_year, window


def test_fiscal_year_for_june_year_end():
    assert fiscal_year(date(2026, 12, 19), 6) == (date(2026, 7, 1), date(2027, 6, 30))
    assert fiscal_year(date(2026, 6, 30), 6) == (date(2025, 7, 1), date(2026, 6, 30))
    assert fiscal_year(date(2026, 12, 19), 12) == (date(2026, 1, 1), date(2026, 12, 31))


def test_window_ends_at_prior_year_end_without_delay():
    w = window(Policy(D("0.045"), 12, "quarter"), date(2026, 7, 1))
    assert len(w) == 12 and w[0] == date(2023, 9, 30) and w[-1] == date(2026, 6, 30)


def test_six_month_delay_ends_december_31():
    w = window(Policy(D("0.045"), 12, "quarter", lag_months=6), date(2026, 7, 1))
    assert w[-1] == date(2025, 12, 31) and w[0] == date(2023, 3, 31)


def test_months_and_quarter_snapping():
    assert window(Policy(D("0.05"), 3, "month"), date(2026, 7, 1)) == [date(2026, 4, 30), date(2026, 5, 31), date(2026, 6, 30)]
    # A 1-month delay lands on May 31, which snaps back to the March 31 quarter-end.
    assert window(Policy(D("0.05"), 1, "quarter", lag_months=1), date(2026, 7, 1)) == [date(2026, 3, 31)]


def test_spendable_uses_latest_valuation_and_skips_periods_before_first_one():
    history = [(date(2026, 3, 31), D("104000")), (date(2026, 6, 30), D("130000"))]
    res = compute(Policy(D("0.05"), 4, "month"), history, date(2026, 7, 1), date(2027, 6, 30))
    assert [v for _, v in res.rows] == [D("104000"), D("104000"), D("104000"), D("130000")]
    assert res.average == D("110500.00") and res.amount == D("5525.00")
    res = compute(Policy(D("0.045"), 12, "quarter"), history, date(2026, 7, 1), date(2027, 6, 30))
    assert res.missing == 10 and res.average == D("117000.00") and res.amount == D("5265.00")


def test_no_value_in_window_means_nothing_to_spend():
    res = compute(Policy(D("0.045"), 12, "quarter", 6), [(date(2026, 3, 31), D("1"))], date(2026, 7, 1), date(2027, 6, 30))
    assert res.amount is None and res.missing == 12


def test_description_reads_plainly():
    text = Policy(D("0.045"), 12, "quarter", 6).describe(6)
    assert text == ("Spend 4.50% of the average of the fund's value at the last 12 quarter-ends. "
                    "The window ends 6 months before the prior fiscal year end (June).")
