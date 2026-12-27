"""Pledge discount rates by pledge length, kept on Account setup.

Dave (2026-12-27): rather than typing a rate on every pledge, keep a small table by pledge
length (for example up to 3 years, up to 5, longer), updated yearly or quarterly. A new
pledge takes the rate for its length; staff can type another with a reason. Under ASC 958-310
a pledge keeps the rate from the day it was made, so editing the table never moves an
existing pledge.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

HUNDRED = Decimal(100)


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def table(conn) -> list[dict]:
    """Rows shortest first, the open-ended row last."""
    return _rows(conn, "SELECT up_to_years, rate FROM pledge_rate ORDER BY up_to_years NULLS LAST")


def term_years(pledge_date: date, last_due: date) -> Decimal:
    return Decimal((last_due - pledge_date).days) / Decimal(365)


def rate_for(rates: list[dict], years: Decimal) -> Decimal | None:
    """The table rate (a fraction, 0.045) for a pledge this long, or None when the table has none."""
    for r in rates:
        if r["up_to_years"] is None or years <= r["up_to_years"]:
            return Decimal(r["rate"])
    return None


def parse(pairs: list[tuple[str, str]]) -> list[tuple[int | None, Decimal]]:
    """[(up_to_years or None, rate fraction)] from the form's rows. Blank rows are dropped."""
    out, seen = [], set()
    for up, pct in pairs:
        up, pct = up.strip(), pct.strip().rstrip("%").strip()
        if not up and not pct:
            continue
        if not pct:
            raise ValueError("Every row needs a rate")
        try:
            rate = Decimal(pct) / HUNDRED
        except InvalidOperation:
            raise ValueError("Each rate must be a number, for example 4.5") from None
        if rate < 0 or rate >= 1:
            raise ValueError("Each rate must be between 0 and 100")
        years = None
        if up:
            if not up.isdigit() or int(up) < 1:
                raise ValueError("Pledge length must be a whole number of years, 1 or more")
            years = int(up)
        if years in seen:
            raise ValueError("Each pledge length can appear only once" if years else
                             "Only one row can be for longer pledges")
        seen.add(years)
        out.append((years, rate))
    return out


def save(conn, rates: list[tuple[int | None, Decimal]], as_of: str, basis: str) -> None:
    conn.execute("DELETE FROM pledge_rate")
    for years, rate in rates:
        conn.execute("INSERT INTO pledge_rate (up_to_years, rate) VALUES (%s, %s)", (years, rate))
    for key, value in (("pledge_rates_as_of", as_of.strip()), ("pledge_rates_basis", basis.strip())):
        conn.execute("INSERT INTO app_setting (key, value) VALUES (%s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))


def settings(conn) -> dict:
    found = {r["key"]: r["value"] for r in _rows(
        conn, "SELECT key, value FROM app_setting WHERE key IN ('pledge_rates_as_of', 'pledge_rates_basis')")}
    return {"as_of": found.get("pledge_rates_as_of", ""), "basis": found.get("pledge_rates_basis", "")}
