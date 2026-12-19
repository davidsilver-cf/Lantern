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


# ---------- underwater rule and admin fee ----------

from app import spending as sp  # noqa: E402

FY = (date(2026, 7, 1), date(2027, 6, 30))
HIST = [(date(2026, 6, 30), D("90000"))]          # one value: average = 90,000
GIFTS = [(date(2020, 1, 1), D("100000"))]          # historic gift value 100,000


def run(policy, restriction="permanent", gifts=GIFTS, is_operating=False, history=HIST):
    return sp.compute(policy, history, *FY, gifts=gifts, restriction=restriction, is_operating=is_operating)


def pol(**kw):
    return sp.Policy(D("0.05"), 1, "quarter", **kw)


def test_underwater_spend_as_usual_still_flags():
    r = run(pol())
    assert r.underwater is True and r.shortfall == D("10000")
    assert r.amount == D("4500.00") and r.total_draw == D("4500.00")


def test_underwater_pause_stops_spending_and_fee():
    r = run(pol(underwater="pause", fee_rate=D("0.005")))
    assert r.amount == D("0.00") and r.fee == 0 and r.total_draw == D("0.00")


def test_underwater_reduce_uses_lower_rate():
    r = run(pol(underwater="reduce", underwater_rate=D("0.02")))
    assert r.base_amount == D("4500.00") and r.amount == D("1800.00")


def test_not_underwater_and_board_funds_are_not_tested():
    assert run(pol(underwater="pause"), gifts=[(date(2020, 1, 1), D("80000"))]).underwater is False
    r = run(pol(underwater="pause"), restriction="board")
    assert r.underwater is None and r.amount == D("4500.00")


def test_gifts_after_the_test_date_do_not_count():
    r = run(pol(), gifts=[(date(2020, 1, 1), D("50000")), (date(2026, 8, 1), D("60000"))])
    assert r.historic_value == D("50000") and r.underwater is False


def test_test_value_is_latest_valuation_on_or_before_prior_year_end():
    r = run(pol(), history=[(date(2025, 12, 31), D("90000")), (date(2026, 9, 30), D("150000"))])
    assert r.test_date == date(2026, 6, 30) and r.test_value == D("90000") and r.underwater is True


def test_admin_fee_included_and_added():
    inc = run(pol(fee_rate=D("0.005")), restriction="board")
    assert (inc.amount, inc.fee, inc.total_draw) == (D("4050.00"), D("450.00"), D("4500.00"))
    add = run(pol(fee_rate=D("0.005"), fee_mode="added"), restriction="board")
    assert (add.amount, add.fee, add.total_draw) == (D("4500.00"), D("450.00"), D("4950.00"))


def test_operating_fund_pays_no_fee():
    r = run(pol(fee_rate=D("0.005")), restriction="board", is_operating=True)
    assert r.fee == 0 and r.amount == D("4500.00")


def test_description_mentions_fee_and_rule():
    text = pol(fee_rate=D("0.005"), underwater="reduce", underwater_rate=D("0.02")).describe(6)
    assert "admin fee of 0.50%" in text and "spends 2.00% instead" in text
