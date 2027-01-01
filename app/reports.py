"""Donor giving reports: giving by year, year-end statements, and the giving summary.

Campfire keeps the books, but a gift posted as a journal never shows on the
Campfire customer page, so Lantern is where donor history is reported.

Years are either calendar years (what a donor's tax statement covers) or the
organization's fiscal years. A fiscal year is named for the calendar year it
ends in: with a June year end, FY2027 runs 1 July 2026 to 30 June 2027.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

BASES = {"calendar": "Calendar year", "fiscal": "Fiscal year"}


def year_of(d: date, basis: str, fy_end_month: int) -> int:
    """The calendar or fiscal year a date falls in."""
    if basis == "fiscal" and fy_end_month != 12 and d.month > fy_end_month:
        return d.year + 1
    return d.year


def year_bounds(year: int, basis: str, fy_end_month: int) -> tuple[date, date]:
    """First and last day of a calendar or fiscal year."""
    if basis != "fiscal" or fy_end_month == 12:
        return date(year, 1, 1), date(year, 12, 31)
    start = date(year - 1, fy_end_month + 1, 1)
    end = date(year, fy_end_month, calendar.monthrange(year, fy_end_month)[1])
    return start, end


def year_label(year: int, basis: str, fy_end_month: int) -> str:
    if basis == "fiscal" and fy_end_month != 12:
        return f"FY{year}"
    return str(year)


def donation_id(g: dict) -> int:
    """The gift a fund line belongs to. Money split across funds is one gift with a line per fund."""
    return g.get("donation_id") or g["id"]


def donations(lines: list[dict]) -> list[dict]:
    """Fund lines as whole gifts, in the same order: the amount is the gift's total, and "lines" holds its funds.

    A split gift's stock_shares is the whole gift's on every line, so it is never added up.
    """
    out: dict[int, dict] = {}
    for g in lines:
        whole = out.setdefault(donation_id(g), {**g, "id": donation_id(g), "amount": Decimal(0), "lines": []})
        whole["amount"] += g["amount"]
        whole["lines"].append(g)
    for whole in out.values():
        whole["lines"].sort(key=lambda g: g["id"])
    return list(out.values())


@dataclass
class Grid:
    """Totals by row (a donor or a fund) and year, with row, column and grand totals."""
    years: list[int]
    rows: list[dict] = field(default_factory=list)   # {key, name, link, by_year: {year: amount}, count, total}
    col_totals: dict[int, Decimal] = field(default_factory=dict)
    col_counts: dict[int, int] = field(default_factory=dict)
    total: Decimal = Decimal(0)
    count: int = 0


def grid(gifts: list[dict], years: list[int], basis: str, fy_end_month: int, key: str, name: str) -> Grid:
    """Group gifts into one row per `key` with a column per year, largest total first.

    Each gift line needs id, donation_id, gift_date, amount, and the `key` and `name` fields.
    Gifts outside `years` are left out. A gift split across funds counts once in each row it
    touches and once in the totals, so the counts by fund can add up to more than their total.
    """
    out = Grid(years=years, col_totals={y: Decimal(0) for y in years}, col_counts={y: 0 for y in years})
    by_key: dict = {}
    seen: set = set()

    def first(*where) -> int:
        """1 the first time a gift shows up somewhere, then 0."""
        new = where not in seen
        seen.add(where)
        return int(new)

    for g in gifts:
        y = year_of(g["gift_date"], basis, fy_end_month)
        if y not in out.col_totals:
            continue
        row = by_key.get(g[key])
        if row is None:
            row = by_key[g[key]] = {"key": g[key], "name": g[name], "by_year": {yy: Decimal(0) for yy in years},
                                    "count": 0, "total": Decimal(0)}
        amount, gift = Decimal(g["amount"]), donation_id(g)
        row["by_year"][y] += amount
        row["count"] += first("row", g[key], gift)
        row["total"] += amount
        out.col_totals[y] += amount
        out.col_counts[y] += first("year", y, gift)
        out.total += amount
        out.count += first("all", gift)
    out.rows = sorted(by_key.values(), key=lambda r: (-r["total"], r["name"]))
    return out


def by_year(gifts: list[dict], basis: str, fy_end_month: int) -> list[dict]:
    """One row per year that has gifts, newest first: count, funds, total, largest gift."""
    years: dict[int, dict] = {}
    for g in donations(gifts):
        y = year_of(g["gift_date"], basis, fy_end_month)
        row = years.setdefault(y, {"year": y, "label": year_label(y, basis, fy_end_month), "count": 0,
                                   "total": Decimal(0), "largest": Decimal(0), "funds": {}})
        amount = Decimal(g["amount"])
        row["count"] += 1
        row["total"] += amount
        row["largest"] = max(row["largest"], amount)
        for line in g["lines"]:
            row["funds"][line["fund"]] = row["funds"].get(line["fund"], Decimal(0)) + line["amount"]
    out = sorted(years.values(), key=lambda r: -r["year"])
    for row in out:
        row["funds"] = sorted(row["funds"].items(), key=lambda kv: (-kv[1], kv[0]))
    return out


def recent_years(today: date, basis: str, fy_end_month: int, count: int = 5) -> list[int]:
    last = year_of(today, basis, fy_end_month)
    return list(range(last - count + 1, last + 1))


def pledge_position(pledge_total: Decimal, paid_by_year_end: Decimal) -> Decimal:
    """What is still owed on a pledge at a year end (never below zero)."""
    return max(Decimal(pledge_total) - Decimal(paid_by_year_end), Decimal(0))
