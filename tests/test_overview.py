"""All pools together on the Dashboard."""

from datetime import date
from decimal import Decimal as D

from app import charts, overview


def V(pool, end, opening, flows, unreal, freq="monthly", fees="0"):
    opening, flows, unreal, fees = map(D, (opening, flows, unreal, fees))
    return {"pool_id": pool, "period_end": end, "frequency": freq, "opening_value": opening, "net_flows": flows,
            "income": D(0), "realized_gl": D(0), "unrealized_gl": unreal, "management_fee": fees, "other_fees": D(0),
            "gain": unreal - fees, "market_value": opening + flows + unreal - fees}


MIXED = [
    V(1, date(2026, 7, 31), "0", "1000", "10"),
    V(1, date(2026, 8, 31), "1010", "100", "-10"),
    V(1, date(2026, 9, 30), "1100", "0", "50", fees="5"),
    V(2, date(2026, 9, 30), "0", "2000", "40", "quarterly"),
    V(1, date(2026, 10, 31), "1145", "0", "55"),
]


def test_combined_periods_carry_values_forward_and_tie():
    now, q3 = overview.combine(MIXED)
    assert q3["period_end"] == date(2026, 9, 30) and q3["frequency"] == "quarterly"
    assert q3["market_value"] == D("3185") and q3["net_flows"] == D("3100") and q3["gain"] == D("85")
    # October: only pool 1 is valued. Pool 2 keeps its value and stays out of the return's base.
    assert now["market_value"] == D("3240") and now["opening_value"] == D("1145") and now["gain"] == D("55")
    assert (now["pools_valued"], now["pools"]) == (1, 2)
    assert q3["market_value"] + now["net_flows"] + now["gain"] == now["market_value"]


def test_all_monthly_pools_stay_monthly():
    out = overview.combine([v for v in MIXED if v["frequency"] == "monthly"])
    assert [v["period_end"].month for v in out] == [10, 9, 8, 7]
    assert overview.combine([]) == []


def test_return_columns_thin_their_labels():
    svg = str(charts.bar_columns([f"M{i}" for i in range(59)], [D("0.01")] * 59, "Return", pct=True))
    assert svg.count('text-anchor="middle" class="tick"') <= 9 and svg.count('class="hit bar"') == 59


def test_fold_keeps_every_dollar():
    parts = [(f"Fund {i}", D(100 - i)) for i in range(11)]
    out = charts.fold(parts)
    assert len(out) == 8 and out[-1][0] == "Other" and sum(v for _, v, _ in out) == sum(v for _, v in parts)
