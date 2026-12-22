"""Rollforward report: how a pool, a fund's pool positions, or a donor's funds got
from their value at the start of a date range to their value at the end.

    beginning value + contributions - distributions + dividends and interest
      + realized gain/loss + unrealized gain/loss - fees = ending value

Values only exist at pool valuations, so a range is read off the valuations:
the beginning is the last valuation before the start date and the ending is the
last valuation on or before the end date. Everything between comes from the
valuations whose period ends inside the range. A gift dated in the range but
after the pool's last valuation shows up once that valuation is saved.

Corpus is historic gift value: every gift that has gone into the pool to date.
Spending doesn't reduce it, so ending corpus = beginning corpus + contributions.

Shares are shown for unitized pools only. A donor's share of a fund's position
follows the same rules as the valuation page: shares bought by their gifts in a
unitized pool, rolled-forward ownership in the others. A donor's distributions
are their share of the fund's (by what they held before the distribution), and
unrealized gain/loss is the figure that balances each line, as it is for pools.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from . import pools as pool_math
from . import reports

ZERO = Decimal(0)
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Period:
    """One valuation's numbers for whatever the line is about (a pool, a fund in a pool, a donor in a fund)."""
    period_end: date
    opening: Decimal
    contributions: Decimal
    distributions: Decimal
    income: Decimal
    realized: Decimal
    unrealized: Decimal
    fees: Decimal
    closing: Decimal
    units_begin: Decimal | None = None
    units: Decimal | None = None


@dataclass
class Line:
    label: str
    href: str | None = None
    unitized: bool = False
    begin_asof: date | None = None
    end_asof: date | None = None
    valuations: int = 0
    begin_corpus: Decimal = ZERO
    begin_value: Decimal = ZERO
    begin_shares: Decimal | None = None
    contributions: Decimal = ZERO
    distributions: Decimal = ZERO
    income: Decimal = ZERO
    realized: Decimal = ZERO
    unrealized: Decimal = ZERO
    fees: Decimal = ZERO
    end_corpus: Decimal = ZERO
    end_value: Decimal = ZERO
    end_shares: Decimal | None = None
    parts: list = field(default_factory=list)   # the lines this one adds up, if any

    @property
    def difference(self) -> Decimal:
        """Zero when the line ties."""
        return (self.begin_value + self.contributions - self.distributions + self.income + self.realized
                + self.unrealized - self.fees - self.end_value)

    @property
    def investment_return(self) -> Decimal:
        return self.income + self.realized + self.unrealized - self.fees


AMOUNTS = ["begin_corpus", "begin_value", "contributions", "distributions", "income", "realized", "unrealized",
           "fees", "end_corpus", "end_value"]


def roll(periods: list[Period], start: date, end: date, label: str, href: str | None = None,
         unitized: bool = False) -> Line:
    """Roll one line forward from start to end. periods: every valuation, oldest first."""
    periods = sorted(periods, key=lambda p: p.period_end)
    before = [p for p in periods if p.period_end < start]
    inside = [p for p in periods if start <= p.period_end <= end]
    line = Line(label, href, unitized, valuations=len(inside))
    if before:
        last = before[-1]
        line.begin_asof = last.period_end
        line.begin_value = last.closing
        line.begin_shares = last.units if unitized else None
    elif unitized:
        line.begin_shares = ZERO
    line.begin_corpus = sum((p.contributions for p in before), ZERO)
    for p in inside:
        line.contributions += p.contributions
        line.distributions += p.distributions
        line.income += p.income
        line.realized += p.realized
        line.unrealized += p.unrealized
        line.fees += p.fees
    line.end_corpus = line.begin_corpus + line.contributions
    if inside:
        line.end_asof = inside[-1].period_end
        line.end_value = inside[-1].closing
        line.end_shares = inside[-1].units if unitized else None
    else:
        line.end_asof = line.begin_asof
        line.end_value = line.begin_value
        line.end_shares = line.begin_shares
    return line


def add_up(label: str, lines: list[Line], href: str | None = None) -> Line:
    """A line that totals others. Shares carry only when every part is in the same one unitized pool."""
    total = Line(label, href, parts=lines)
    for ln in lines:
        for a in AMOUNTS:
            setattr(total, a, getattr(total, a) + getattr(ln, a))
        total.valuations += ln.valuations
    dates = [ln.begin_asof for ln in lines if ln.begin_asof]
    total.begin_asof = min(dates) if dates else None
    dates = [ln.end_asof for ln in lines if ln.end_asof]
    total.end_asof = max(dates) if dates else None
    if len(lines) == 1 and lines[0].unitized:
        total.unitized = True
        total.begin_shares, total.end_shares = lines[0].begin_shares, lines[0].end_shares
    return total


# ---------- date ranges ----------

def presets(today: date, fy_end_month: int) -> list[dict]:
    """Quick ranges for the date picker."""
    fy = reports.year_of(today, "fiscal", fy_end_month)
    fy_start, _ = reports.year_bounds(fy, "fiscal", fy_end_month)
    last_start, last_end = reports.year_bounds(fy - 1, "fiscal", fy_end_month)
    fy_name = reports.year_label(fy, "fiscal", fy_end_month)
    last_name = reports.year_label(fy - 1, "fiscal", fy_end_month)
    return [
        {"label": f"{fy_name} to date", "start": fy_start, "end": today},
        {"label": last_name, "start": last_start, "end": last_end},
        {"label": f"{today.year} to date", "start": date(today.year, 1, 1), "end": today},
        {"label": str(today.year - 1), "start": date(today.year - 1, 1, 1), "end": date(today.year - 1, 12, 31)},
        {"label": "Since inception", "start": date(1900, 1, 1), "end": today},
    ]


def parse_range(raw_start: str | None, raw_end: str | None, today: date, fy_end_month: int) -> tuple[date, date, str | None]:
    """The range asked for, or this fiscal year to date. Returns (start, end, error)."""
    default = presets(today, fy_end_month)[0]
    if not raw_start and not raw_end:
        return default["start"], default["end"], None
    try:
        start = date.fromisoformat(raw_start) if raw_start else default["start"]
        end = date.fromisoformat(raw_end) if raw_end else today
    except ValueError:
        return default["start"], default["end"], "Enter dates as YYYY-MM-DD"
    if end < start:
        return default["start"], default["end"], "The end date is before the start date"
    return start, end, None


# ---------- reading the valuations ----------

def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def pool_periods(conn, pool_id: int) -> list[Period]:
    return [Period(v["period_end"], v["opening_value"], v["contributions"], v["distributions"], v["income"],
                   v["realized_gl"], v["unrealized_gl"], v["management_fee"] + v["other_fees"], v["market_value"],
                   v["units_begin"], v["total_units"])
            for v in _rows(conn, "SELECT * FROM pool_valuation WHERE pool_id = %s ORDER BY period_end", (pool_id,))]


def position_periods(conn, fund_id: int, pool_id: int) -> list[Period]:
    """A fund's lines in one pool's valuations."""
    return [Period(a["period_end"], a["opening_balance"], a["contributions"], a["distributions"], a["income"],
                   a["realized_gl"], a["unrealized_gl"], a["management_fee"] + a["other_fees"], a["closing_balance"],
                   a["units_begin"], a["units"])
            for a in _rows(conn, """
                SELECT a.*, v.period_end FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
                WHERE a.fund_id = %s AND v.pool_id = %s ORDER BY v.period_end
            """, (fund_id, pool_id))]


def _spread(total: Decimal, weights: dict[int, Decimal]) -> dict[int, Decimal]:
    """Split total by weights to the cent; the remainder goes to the largest weight."""
    w = sum(weights.values(), ZERO)
    if not weights or w <= 0:
        return {d: ZERO for d in weights}
    out = {d: (total * x / w).quantize(CENT, rounding=ROUND_HALF_UP) for d, x in weights.items()}
    top = max(weights, key=lambda d: (weights[d], -d))
    out[top] += total - sum(out.values(), ZERO)
    return out


def donor_periods(conn, fund_id: int, pool_id: int, unitized: bool) -> dict[int, list[Period]]:
    """Each donor's share of a fund's position in a pool, valuation by valuation.

    A donor's value at each valuation follows the valuation page (shares bought by
    their gifts, or rolled-forward ownership). Their contributions are their gifts
    that bought in at that valuation; distributions, dividends and interest,
    realized gain/loss and fees are their share of the fund's; and unrealized
    gain/loss balances. Donors always add up to the fund.
    """
    lines = _rows(conn, """
        SELECT a.*, v.id AS valuation_id, v.period_end, v.unit_value_begin, v.period_start,
               v.share_method AS method
        FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
        WHERE a.fund_id = %s AND v.pool_id = %s ORDER BY v.period_end
    """, (fund_id, pool_id))
    # Each gift slice buys in at the first valuation on or after its date.
    gifts = _rows(conn, """
        SELECT g.donor_id, v.id AS valuation_id, sum(gp.amount) AS amount,
               sum(gp.amount / nullif(v.unit_value_begin, 0)) AS units
        FROM gift g JOIN gift_pool gp ON gp.gift_id = g.id AND gp.pool_id = %s
        JOIN LATERAL (SELECT id, unit_value_begin FROM pool_valuation v
                      WHERE v.pool_id = %s AND v.period_end >= g.gift_date
                      ORDER BY v.period_end LIMIT 1) v ON TRUE
        WHERE g.fund_id = %s GROUP BY g.donor_id, v.id
    """, (pool_id, pool_id, fund_id))
    by_val: dict[int, dict[int, dict]] = {}
    for g in gifts:
        by_val.setdefault(g["valuation_id"], {})[g["donor_id"]] = g

    if unitized:
        bought: dict[int, Decimal] = {}
        shares_by_period = []
        for a in lines:
            for d, g in by_val.get(a["valuation_id"], {}).items():
                bought[d] = bought.get(d, ZERO) + (g["units"] or ZERO)
            shares_by_period.append(pool_math.donor_shares(a["closing_balance"], a["gain"], dict(bought)))
    else:
        # In an average-daily-balance pool, donors share each period by ADB, as on the valuation page.
        dated_rows = _rows(conn, """
            SELECT g.donor_id, v.id AS valuation_id, g.gift_date, sum(gp.amount) AS amount
            FROM gift g JOIN gift_pool gp ON gp.gift_id = g.id AND gp.pool_id = %s
            JOIN LATERAL (SELECT id FROM pool_valuation v
                          WHERE v.pool_id = %s AND v.period_end >= g.gift_date
                          ORDER BY v.period_end LIMIT 1) v ON TRUE
            WHERE g.fund_id = %s GROUP BY g.donor_id, v.id, g.gift_date
        """, (pool_id, pool_id, fund_id))
        dated: dict[int, dict[int, list]] = {}
        for g in dated_rows:
            dated.setdefault(g["valuation_id"], {}).setdefault(g["donor_id"], []).append((g["gift_date"], g["amount"]))
        shares_by_period = pool_math.ownership_series([
            pool_math.FundPeriod(a["opening_balance"], a["contributions"], a["distributions"], a["closing_balance"],
                                 a["gain"], {d: g["amount"] for d, g in by_val.get(a["valuation_id"], {}).items()},
                                 dated.get(a["valuation_id"], {}) if a["method"] != "start" and a["period_start"] else None,
                                 a["period_start"], a["period_end"])
            for a in lines])

    out: dict[int, list[Period]] = {}
    held: dict[int, tuple[Decimal, Decimal | None]] = {}   # donor -> (value, shares) at the last valuation
    for a, shares in zip(lines, shares_by_period):
        gave = {d: g["amount"] for d, g in by_val.get(a["valuation_id"], {}).items()}
        donors = sorted(set(held) | set(shares) | set(gave))
        if not donors:
            continue
        opening = {d: held.get(d, (ZERO, None))[0] for d in donors}
        frac = {d: shares[d][0] if d in shares else ZERO for d in donors}
        closing = {d: shares[d][2] if d in shares else ZERO for d in donors}
        dist = _spread(a["distributions"], {d: opening[d] + gave.get(d, ZERO) for d in donors})
        inc = _spread(a["income"], frac)
        real = _spread(a["realized_gl"], frac)
        fees = _spread(a["management_fee"] + a["other_fees"], frac)
        for d in donors:
            c = gave.get(d, ZERO)
            unreal = closing[d] - opening[d] - c + dist[d] - inc[d] - real[d] + fees[d]
            units = a["units"] * frac[d] if unitized else None
            out.setdefault(d, []).append(Period(a["period_end"], opening[d], c, dist[d], inc[d], real[d], unreal,
                                                fees[d], closing[d], held.get(d, (ZERO, ZERO))[1] if unitized else None,
                                                units))
        held = {d: (closing[d], a["units"] * frac[d] if unitized else None) for d in donors if d in shares}
    return out


# ---------- the reports ----------

def for_pool(conn, pool: dict, start: date, end: date) -> list[Line]:
    return [roll(pool_periods(conn, pool["id"]), start, end, pool["name"], unitized=pool["unitized"])]


def for_all_pools(conn, start: date, end: date) -> list[Line]:
    """One line per pool that has been valued."""
    return [roll(pool_periods(conn, p["id"]), start, end, p["name"], f'/pools/{p["id"]}', p["unitized"])
            for p in _rows(conn, """
                SELECT id, name, unitized FROM pool p
                WHERE EXISTS (SELECT 1 FROM pool_valuation v WHERE v.pool_id = p.id) ORDER BY name
            """)]


def _fund_pools(conn, fund_id: int) -> list[dict]:
    return _rows(conn, """
        SELECT DISTINCT p.id, p.name, p.unitized FROM pool p
        WHERE EXISTS (SELECT 1 FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
                      WHERE a.fund_id = %(f)s AND v.pool_id = p.id)
           OR EXISTS (SELECT 1 FROM fund_pool fp WHERE fp.fund_id = %(f)s AND fp.pool_id = p.id)
        ORDER BY p.name
    """, {"f": fund_id})


def for_fund(conn, fund_id: int, start: date, end: date) -> list[Line]:
    """One line per pool the fund is or was in."""
    return [roll(position_periods(conn, fund_id, p["id"]), start, end, p["name"], f'/pools/{p["id"]}', p["unitized"])
            for p in _fund_pools(conn, fund_id)]


def for_donor(conn, donor_id: int, start: date, end: date) -> list[Line]:
    """One line per fund the donor gave to, adding up the donor's share in each of its pools.
    A fund with nothing in the range (the donor's first gift came later) is left out."""
    funds = _rows(conn, """
        SELECT DISTINCT f.id, f.number, f.name FROM gift g JOIN fund f ON f.id = g.fund_id
        WHERE g.donor_id = %s ORDER BY f.number
    """, (donor_id,))
    out = []
    for f in funds:
        parts = []
        for p in _rows(conn, """
            SELECT DISTINCT p.id, p.name, p.unitized FROM gift g JOIN gift_pool gp ON gp.gift_id = g.id
            JOIN pool p ON p.id = gp.pool_id WHERE g.donor_id = %s AND g.fund_id = %s ORDER BY p.name
        """, (donor_id, f["id"])):
            periods = donor_periods(conn, f["id"], p["id"], p["unitized"]).get(donor_id, [])
            parts.append(roll(periods, start, end, p["name"], f'/pools/{p["id"]}', p["unitized"]))
        line = add_up(f'{f["number"]} {f["name"]}', parts, f'/funds/{f["id"]}')
        if any(getattr(line, a) for a in AMOUNTS):   # leave out funds the donor only gave to after the range
            out.append(line)
    return out


def report(lines: list[Line], start: date, end: date, total_label: str | None = None) -> dict:
    """What the template needs."""
    return {
        "start": start, "end": end, "lines": lines,
        "total": add_up(total_label, lines) if total_label and len(lines) > 1 else None,
        "shares": any(ln.unitized for ln in lines),
    }


CSV_HEADER = ["Line", "Beginning as of", "Ending as of", "Valuations", "Beginning corpus", "Beginning value",
              "Beginning shares", "Contributions", "Distributions", "Dividends and interest", "Realized gain/loss",
              "Unrealized gain/loss", "Fees", "Ending corpus", "Ending value", "Ending shares"]


def csv_rows(lines: list[Line], total: Line | None) -> list[list[str]]:
    def num(x):
        return "" if x is None else f"{x:.2f}"

    def shares(x, ln):
        return "" if x is None or not ln.unitized else f"{x:.6f}"

    out = []
    for ln in lines + ([total] if total else []):
        out.append([ln.label, ln.begin_asof.isoformat() if ln.begin_asof else "",
                    ln.end_asof.isoformat() if ln.end_asof else "", ln.valuations,
                    num(ln.begin_corpus), num(ln.begin_value), shares(ln.begin_shares, ln), num(ln.contributions),
                    num(ln.distributions), num(ln.income), num(ln.realized), num(ln.unrealized), num(ln.fees),
                    num(ln.end_corpus), num(ln.end_value), shares(ln.end_shares, ln)])
    return out
