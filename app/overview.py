"""All pools together, for the Dashboard: every pool's valuations combined period by period.

Pools can be valued on different schedules. When any pool has a quarterly valuation the
combined periods are calendar quarters, otherwise calendar months. A pool with no
valuation in a period keeps its last value, so the combined value never drops just
because one pool hasn't been valued yet.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

ZERO = Decimal(0)
FLOWS = ["net_flows", "income", "realized_gl", "unrealized_gl", "management_fee", "other_fees", "gain"]


def bucket_start(period: dict) -> date:
    """First day of the calendar month or quarter a combined period covers."""
    d = period["period_end"]
    return date(d.year, (d.month - 1) // 3 * 3 + 1 if period["frequency"] == "quarterly" else d.month, 1)


def combine(valuations: list[dict]) -> list[dict]:
    """Combined periods, newest first, shaped like pool_valuation rows so the pool charts can draw them.

    opening_value covers only the pools valued in the period: it is the base for that
    period's return, and a pool that hasn't been valued has no return to count yet.
    """
    if not valuations:
        return []
    quarterly = any(v["frequency"] == "quarterly" for v in valuations)

    def bucket(d: date) -> tuple[int, int]:
        return d.year, (d.month - 1) // 3 if quarterly else d.month

    periods: dict[tuple[int, int], list[dict]] = {}
    for v in sorted(valuations, key=lambda v: v["period_end"]):
        periods.setdefault(bucket(v["period_end"]), []).append(v)

    held: dict[int, Decimal] = {}   # pool -> value at its last valuation so far
    out = []
    for vals in periods.values():
        opening: dict[int, Decimal] = {}
        for v in vals:
            opening.setdefault(v["pool_id"], v["opening_value"])
            held[v["pool_id"]] = v["market_value"]
        row = {k: sum((v[k] for v in vals), ZERO) for k in FLOWS}
        row.update(period_end=vals[-1]["period_end"], frequency="quarterly" if quarterly else "monthly",
                   opening_value=sum(opening.values(), ZERO), market_value=sum(held.values(), ZERO),
                   pools_valued=len(opening), pools=len(held))
        out.append(row)
    return out[::-1]
