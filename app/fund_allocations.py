"""Allocation records: a saved split across funds, in percents (Dave, 2026-12-21).

Instead of listing the funds on every gift or distribution, staff pick a record
(for a donor, their default comes first) and type the total; Lantern splits it.
A record says nothing about pools: each fund's own default pool mix still applies.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

CENT = Decimal("0.01")
HUNDRED = Decimal(100)


def records(conn, donor_id: int | None = None) -> list[dict]:
    """Records with their lines: the donor's own first (default first), then shared ones.
    With no donor, every record, the shared ones first."""
    from .staff import rows

    found = rows(conn, """
        SELECT a.id, a.name, a.donor_id, d.name AS donor, (d.default_allocation_id = a.id) AS is_default
        FROM fund_allocation a LEFT JOIN donor d ON d.id = a.donor_id
        WHERE %(donor)s::int IS NULL OR a.donor_id IS NULL OR a.donor_id = %(donor)s
        ORDER BY CASE WHEN %(donor)s::int IS NULL THEN (a.donor_id IS NOT NULL)::int ELSE (a.donor_id IS NULL)::int END,
                 (d.default_allocation_id = a.id) IS TRUE DESC, d.name NULLS FIRST, a.name
    """, {"donor": donor_id})
    for r in found:
        r["lines"] = lines(conn, r["id"])
        r["label"] = r["name"] + (f" ({r['donor']})" if r["donor"] and donor_id is None else "")
    return found


def lines(conn, allocation_id: int) -> list[dict]:
    from .staff import rows

    return rows(conn, """
        SELECT l.fund_id, l.pct, f.number || ' ' || f.name AS fund
        FROM fund_allocation_line l JOIN fund f ON f.id = l.fund_id
        WHERE l.allocation_id = %s ORDER BY l.pct DESC, f.number
    """, (allocation_id,))


def parse_lines(pairs: list[tuple[str, str]]) -> list[tuple[int, Decimal]]:
    """[(fund_id, pct)] from the form; each fund once, every percent above 0, total 100."""
    out, seen = [], set()
    for f, p in pairs:
        if not f.strip() and not p.strip():
            continue
        if not f.strip().isdigit():
            raise ValueError("Pick a fund on every line")
        try:
            pct = Decimal(p.strip().rstrip("%"))
        except InvalidOperation:
            raise ValueError("Every fund line needs a percent") from None
        if pct <= 0 or pct > HUNDRED:
            raise ValueError("Each percent must be above 0 and at most 100")
        fund = int(f)
        if fund in seen:
            raise ValueError("Each fund can appear only once")
        seen.add(fund)
        out.append((fund, pct))
    if not out:
        raise ValueError("Add at least one fund")
    if sum(p for _, p in out) != HUNDRED:
        raise ValueError(f"The percents add up to {format(sum(p for _, p in out).normalize(), 'f')}%; they must add up to 100%")
    return out


def save(conn, allocation_id: int | None, name: str, donor_id: int | None,
         parsed: list[tuple[int, Decimal]], make_default: bool = False) -> int:
    if not name.strip():
        raise ValueError("Give the allocation a name")
    if allocation_id is None:
        allocation_id = conn.execute("INSERT INTO fund_allocation (name, donor_id) VALUES (%s, %s) RETURNING id",
                                     (name.strip(), donor_id)).fetchone()[0]
    else:
        conn.execute("UPDATE fund_allocation SET name = %s WHERE id = %s", (name.strip(), allocation_id))
        conn.execute("DELETE FROM fund_allocation_line WHERE allocation_id = %s", (allocation_id,))
    for fund, pct in parsed:
        conn.execute("INSERT INTO fund_allocation_line (allocation_id, fund_id, pct) VALUES (%s, %s, %s)",
                     (allocation_id, fund, pct))
    if make_default and donor_id:
        conn.execute("UPDATE donor SET default_allocation_id = %s WHERE id = %s", (allocation_id, donor_id))
    return allocation_id


def split(amount: Decimal, pcts: list[tuple[int, Decimal]]) -> list[tuple[int, Decimal]]:
    """Split an amount by percents to the cent; the rounding difference goes to the largest line."""
    out = [(f, (amount * p / HUNDRED).quantize(CENT)) for f, p in pcts]
    diff = amount.quantize(CENT) - sum(a for _, a in out)
    if diff and out:
        i = max(range(len(out)), key=lambda k: pcts[k][1])
        out[i] = (out[i][0], out[i][1] + diff)
    return out
