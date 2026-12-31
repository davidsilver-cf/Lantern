"""Where a pledge's money goes: its fund split and, for a one-fund pledge, its own pool mix.

Dave (2026-12-22): a pledge takes the same allocation choices as a gift. The split is stored
as percents on the pledge; each payment recorded against it is split the same way.
"""

from __future__ import annotations

from decimal import Decimal

from . import fund_allocations


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def funds(conn, pledge_id: int) -> list[dict]:
    """[{fund_id, fund, pct, restriction}], largest first. A pledge saved before splits existed is 100% its fund."""
    found = _rows(conn, """
        SELECT pf.fund_id, f.number || ' ' || f.name AS fund, pf.pct,
               coalesce(pf.restriction, f.restriction) AS restriction
        FROM pledge_fund pf JOIN fund f ON f.id = pf.fund_id WHERE pf.pledge_id = %s ORDER BY pf.pct DESC, f.number
    """, (pledge_id,))
    if found:
        return found
    return _rows(conn, """SELECT p.fund_id, f.number || ' ' || f.name AS fund, 100::numeric AS pct,
                                 f.restriction
                          FROM pledge p JOIN fund f ON f.id = p.fund_id WHERE p.id = %s""", (pledge_id,))


def with_funds(conn, pledges: list[dict]) -> list[dict]:
    """Each pledge plus "funds": every fund it goes to, with its percent and share of the total."""
    out = []
    for p in pledges:
        split = funds(conn, p["id"])
        shares = dict(fund_allocations.split(p["total_amount"], [(f["fund_id"], f["pct"]) for f in split]))
        out.append({**p, "funds": [{**f, "amount": shares[f["fund_id"]]} for f in split]})
    return out


def pool_mix(conn, pledge_id: int) -> dict[int, Decimal]:
    return {r["pool_id"]: r["pct"] for r in _rows(conn, "SELECT pool_id, pct FROM pledge_pool_mix WHERE pledge_id = %s",
                                                    (pledge_id,))}


def save(conn, pledge_id: int, pcts: list[tuple[int, Decimal]], mix: dict[int, Decimal] | None,
         classes: dict[int, str] | None = None) -> None:
    conn.execute("DELETE FROM pledge_fund WHERE pledge_id = %s", (pledge_id,))
    for fund_id, pct in pcts:
        conn.execute("INSERT INTO pledge_fund (pledge_id, fund_id, pct, restriction) VALUES (%s, %s, %s, %s)",
                     (pledge_id, fund_id, pct, (classes or {}).get(fund_id)))
    conn.execute("DELETE FROM pledge_pool_mix WHERE pledge_id = %s", (pledge_id,))
    for pool_id, pct in (mix or {}).items():
        conn.execute("INSERT INTO pledge_pool_mix (pledge_id, pool_id, pct) VALUES (%s, %s, %s)", (pledge_id, pool_id, pct))


def next_due(conn, pledge_id: int) -> Decimal:
    """What's left on the earliest installment not yet covered by payments recorded in Lantern."""
    sched = _rows(conn, "SELECT amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq", (pledge_id,))
    paid = _rows(conn, "SELECT coalesce(sum(amount), 0) AS s FROM gift WHERE pledge_id = %s", (pledge_id,))[0]["s"]
    covered = Decimal(0)
    for r in sched:
        covered += r["amount"]
        if covered > paid:
            return min(r["amount"], covered - paid)
    return Decimal(0)


def payment_lines(conn, pledge_id: int, amount: Decimal) -> list[dict]:
    """A payment split the pledge's way, as gift form lines."""
    pcts = [(r["fund_id"], r["pct"]) for r in funds(conn, pledge_id)]
    return [{"fund_id": f, "amount": format(a, "f")} for f, a in fund_allocations.split(amount, pcts)]
