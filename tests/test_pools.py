from decimal import Decimal as D

import pytest

from app.pools import Flow, Holding, allocate, donor_shares


def test_first_unitized_valuation_buys_units_at_ten():
    r = allocate({}, {1: Flow(D("60000")), 2: Flow(D("40000"))}, D("105000"), unitized=True)
    a1, a2 = r.allocations
    assert a1.units == D("6000") and a2.units == D("4000")
    assert r.unit_value_close == D("10.5")
    assert (a1.closing_balance, a2.closing_balance) == (D("63000.00"), D("42000.00"))
    assert (a1.gain, a2.gain) == (D("3000.00"), D("2000.00"))
    assert r.gain == D("5000")


def test_new_money_buys_units_at_opening_value():
    opening = {1: Holding(D("63000"), D("6000")), 2: Holding(D("42000"), D("4000"))}
    r = allocate(opening, {2: Flow(D("21000"))}, D("120000"), unitized=True)
    a1, a2 = r.allocations
    assert a2.units == D("6000")          # 4000 + 21000 / 10.50
    assert a1.ownership == D("0.5")
    assert a1.closing_balance + a2.closing_balance == D("120000")


def test_ownership_pool_uses_balance_plus_flows():
    opening = {1: Holding(D("75000")), 2: Holding(D("25000"))}
    r = allocate(opening, {2: Flow(D("0"), D("5000"))}, D("99000"), unitized=False)
    a1, a2 = r.allocations
    assert a1.ownership == D("75000") / D("95000")
    assert a1.closing_balance + a2.closing_balance == D("99000")
    assert a2.distributions == D("5000")


def test_rounding_remainder_keeps_total_exact():
    r = allocate({}, {1: Flow(D("1")), 2: Flow(D("1")), 3: Flow(D("1"))}, D("100.00"), unitized=False)
    assert sum(a.closing_balance for a in r.allocations) == D("100.00")


def test_nothing_to_allocate_to():
    with pytest.raises(ValueError):
        allocate({}, {}, D("5000"), unitized=True)


def test_overdrawn_fund_is_rejected():
    with pytest.raises(ValueError):
        allocate({1: Holding(D("100"), D("10"))}, {1: Flow(D("0"), D("500"))}, D("0"), unitized=True)


def test_donor_shares_follow_gifts_and_add_up():
    s = donor_shares(D("1000.00"), D("100.00"), {7: D("1"), 8: D("2")})
    assert s[8][0] == D(2) / D(3)
    assert sum(v[2] for v in s.values()) == D("1000.00")
    assert sum(v[1] for v in s.values()) == D("100.00")


def test_fees_and_unrealized_roll_forward_and_allocate():
    opening = {1: Holding(D("75000"), D("7500")), 2: Holding(D("25000"), D("2500"))}
    r = allocate(opening, {2: Flow(D("10000"))}, D("114000"), unitized=True,
                 management_fee=D("500"), other_fees=D("100"))
    # 100,000 + 10,000 + unrealized - 500 - 100 = 114,000
    assert r.unrealized == D("4600")
    assert r.gain == D("4000")
    assert r.units_begin == D("10000") and r.units_new == D("1000") and r.total_units == D("11000")
    assert r.unit_value_open == D("10") and r.unit_value_close == D("114000") / D("11000")
    a1, a2 = r.allocations
    assert a2.units_begin == D("2500") and a2.units_new == D("1000") and a2.units == D("3500")
    assert a1.management_fee + a2.management_fee == D("500")
    assert a1.other_fees + a2.other_fees == D("100")
    assert a1.unrealized + a2.unrealized == D("4600")
    for a in (a1, a2):
        assert a.opening_balance + a.contributions + a.unrealized - a.management_fee - a.other_fees == a.closing_balance


def test_negative_fee_rejected():
    with pytest.raises(ValueError):
        allocate({1: Holding(D("1"), D("1"))}, {}, D("1"), unitized=True, management_fee=D("-1"))


def test_fund_ownership_rolls_forward():
    from app.pools import FundPeriod, fund_ownership
    periods = [
        # Donor 1 gives 100k; the fund grows 10%.
        FundPeriod(D("0"), D("100000"), D("0"), D("110000"), D("10000"), {1: D("100000")}),
        # Donor 2 gives 110k, so each now owns half; the fund grows to 230k.
        FundPeriod(D("110000"), D("110000"), D("0"), D("230000"), D("10000"), {2: D("110000")}),
    ]
    out = fund_ownership(periods)
    assert out[1][0] == D("0.5") and out[2][0] == D("0.5")
    assert out[1][2] + out[2][2] == D("230000")
    # By gifts alone donor 1 would own 100/210; ownership follows value, not gifts.
    assert out[1][2] == D("115000.00")


def test_fund_ownership_distributions_reduce_stakes_evenly():
    from app.pools import FundPeriod, fund_ownership
    periods = [
        FundPeriod(D("0"), D("300"), D("0"), D("300"), D("0"), {1: D("100"), 2: D("200")}),
        FundPeriod(D("300"), D("0"), D("30"), D("270"), D("0"), {}),
    ]
    out = fund_ownership(periods)
    assert out[1][2] == D("90.00") and out[2][2] == D("180.00")


def test_income_and_realized_are_their_own_lines():
    opening = {1: Holding(D("60000"), D("6000")), 2: Holding(D("40000"), D("4000"))}
    r = allocate(opening, {}, D("103000"), unitized=True, management_fee=D("200"), other_fees=D("50"),
                 realized=D("-1000"), income=D("750"))
    # 100,000 + 750 income - 1,000 realized + unrealized - 250 fees = 103,000
    assert r.unrealized == D("3500")
    assert r.gain == D("3000")
    a1, a2 = r.allocations
    assert (a1.income, a2.income) == (D("450.00"), D("300.00"))
    assert (a1.realized, a2.realized) == (D("-600.00"), D("-400.00"))
    for a in (a1, a2):
        assert (a.opening_balance + a.contributions + a.income + a.realized + a.unrealized
                - a.management_fee - a.other_fees) == a.closing_balance
