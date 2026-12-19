"""Average daily balance: the stretches, the average and sharing results by it."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app import pools as pm


def test_example_from_the_thread():
    # $100,000 for 60 days, then $110,000 for 31 days of a 91-day quarter.
    r = pm.average_daily_balance(D("100000"), [pm.DatedFlow(date(2027, 3, 2), D("10000"), "Gift 1")],
                                 date(2027, 1, 1), date(2027, 3, 31))
    assert r.period_days == 90  # Q1 2027 has 90 days
    assert [(s.start, s.end, s.days, s.balance) for s in r.stretches] == [
        (date(2027, 1, 1), date(2027, 3, 1), 60, D("100000")),
        (date(2027, 3, 2), date(2027, 3, 31), 30, D("110000")),
    ]
    assert r.adb == D("103333.33")
    assert sum(s.days for s in r.stretches) == r.period_days


def test_same_day_flows_are_one_stretch_and_distributions_reduce():
    r = pm.average_daily_balance(D("1000"), [
        pm.DatedFlow(date(2026, 1, 11), D("500"), "Gift 7"),
        pm.DatedFlow(date(2026, 1, 11), D("-200"), "Distribution 2"),
        pm.DatedFlow(date(2026, 1, 21), D("-300"), "Distribution 3"),
    ], date(2026, 1, 1), date(2026, 1, 31))
    assert [(s.days, s.balance) for s in r.stretches] == [(10, D("1000")), (10, D("1300")), (11, D("1000"))]
    assert "Gift 7" in r.stretches[1].event and "Distribution 2" in r.stretches[1].event
    assert r.adb == D("1096.77")  # (10,000 + 13,000 + 11,000) / 31


def test_money_on_the_first_day_counts_for_the_whole_period():
    r = pm.average_daily_balance(D(0), [pm.DatedFlow(date(2025, 12, 20), D("900"), "Gift 1")],
                                 date(2026, 1, 1), date(2026, 1, 31))
    assert len(r.stretches) == 1 and r.adb == D("900.00")


def test_negative_balance_is_refused():
    with pytest.raises(ValueError, match="goes negative"):
        pm.average_daily_balance(D("100"), [pm.DatedFlow(date(2026, 1, 5), D("-200"), "Distribution 1")],
                                 date(2026, 1, 1), date(2026, 1, 31))


def test_first_period_start():
    assert pm.period_start(None, date(2026, 3, 31), "quarterly") == date(2026, 1, 1)
    assert pm.period_start(None, date(2026, 2, 28), "monthly") == date(2026, 2, 1)
    assert pm.period_start(date(2026, 1, 31), date(2026, 2, 28), "monthly") == date(2026, 2, 1)
    assert pm.period_start(None, date(2026, 1, 31), "quarterly") == date(2025, 11, 1)


def test_results_shared_by_adb_not_ending_balance():
    # Both funds start at 100,000. Fund 2 adds 100,000 on the last day of a 30-day month.
    opening = {1: pm.Holding(D("100000")), 2: pm.Holding(D("100000"))}
    flows = {2: pm.Flow(D("100000"))}
    adb = {1: D("100000"), 2: D("103333.33")}
    # Pool earned 6,000 net: 300,000 + 6,000 = 306,000.
    r = pm.allocate(opening, flows, D("306000"), unitized=False, management_fee=D("300"), income=D("1000"), adb=adb)
    a1, a2 = r.allocations
    assert a1.result_share == pytest.approx(D("100000") / D("203333.33"))
    assert a1.gain + a2.gain == D("6000")
    assert a1.closing_balance + a2.closing_balance == D("306000")
    assert a1.gain == D("2950.82")       # 6,000 x 100,000 / 203,333.33
    assert a1.adb == D("100000") and a2.adb == D("103333.33")
    assert a1.ownership == a1.closing_balance / D("306000")
    # Each component adds up.
    for name in ("income", "realized", "unrealized", "management_fee", "other_fees"):
        assert getattr(a1, name) + getattr(a2, name) == getattr(r, name)


def test_without_adb_the_old_rule_stands():
    opening = {1: pm.Holding(D("100000")), 2: pm.Holding(D("100000"))}
    r = pm.allocate(opening, {2: pm.Flow(D("100000"))}, D("306000"), unitized=False)
    assert r.allocations[0].gain == D("2000.00") and r.allocations[0].adb is None


def test_donor_shares_follow_average_daily_balance():
    from datetime import date
    from decimal import Decimal as D
    from app.pools import FundPeriod, fund_ownership
    # Month 1: Ada gives 1,000 on day 1. Month 2: Bo gives 1,000 on Feb 15; the fund earns 100.
    p1 = FundPeriod(D(0), D(1000), D(0), D(1000), D(0), {1: D(1000)}, {1: [(date(2026, 1, 1), D(1000))]},
                    date(2026, 1, 1), date(2026, 1, 31))
    p2 = FundPeriod(D(1000), D(1000), D(0), D(2100), D(100), {2: D(1000)}, {2: [(date(2026, 2, 15), D(1000))]},
                    date(2026, 2, 1), date(2026, 2, 28))
    out = fund_ownership([p1, p2])
    assert out[1][1] + out[2][1] == D(100) and out[1][2] + out[2][2] == D(2100)
    # Bo held his 1,000 for 14 of 28 days, so he earns a third of the gain, not half.
    assert out[2][1] == D("33.33") and out[1][1] == D("66.67")
    # Without dates (start-of-period pools) the stakes split it evenly.
    flat = fund_ownership([FundPeriod(p.opening, p.contributions, p.distributions, p.closing, p.gain, p.gifts)
                           for p in (p1, p2)])
    assert flat[2][1] == D("50.00")
