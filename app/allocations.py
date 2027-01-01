"""How a fund's money is spread across investment pools.

Each fund has a default pool mix (percentages that add up to 100%). Each gift
copies that mix when it is recorded, or staff give the gift its own mix, for
example 100% to one pool for a gift meant for a special use. The gift is split
into one slice per pool (gift_pool), and each slice buys into its pool: shares
at the pool's beginning NAV in a unitized pool, ownership in the others. A slice
counts in its pool from the day its money is invested (the gift_slice view's
entered_on); until then it is the fund's cash, waiting.

A pool valuation then allocates results to each fund's position in that pool,
and donor shares within a position follow the donors' slices in that pool.
Distributions are split across pools by the fund's default mix when they are
created (distribution_pool).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .pools import INITIAL_NAV

CENT = Decimal("0.01")
HUNDRED = Decimal(100)


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def fund_mix(conn, fund_id: int) -> list[dict]:
    """The fund's default mix: [{pool_id, pool, unitized, pct}], largest first."""
    return _rows(conn, """
        SELECT fp.pool_id, p.name AS pool, p.unitized, fp.pct FROM fund_pool fp JOIN pool p ON p.id = fp.pool_id
        WHERE fp.fund_id = %s ORDER BY fp.pct DESC, p.name
    """, (fund_id,))


def all_mixes(conn) -> dict[int, dict[int, Decimal]]:
    """fund_id -> {pool_id: pct} for every fund, for the gift form."""
    out: dict[int, dict[int, Decimal]] = {}
    for r in _rows(conn, "SELECT fund_id, pool_id, pct FROM fund_pool"):
        out.setdefault(r["fund_id"], {})[r["pool_id"]] = r["pct"]
    return out


def describe(mix: list[dict]) -> str:
    return " · ".join(f'{m["pool"]} {m["pct"].normalize():f}%' for m in mix)


def parse_mix(form: dict, pool_ids: list[int], prefix: str = "pct_") -> dict[int, Decimal]:
    """Read pct_<pool_id> fields. Blank or 0 means none in that pool; the rest must add up to 100."""
    mix: dict[int, Decimal] = {}
    for pid in pool_ids:
        raw = str(form.get(f"{prefix}{pid}", "") or "").strip().rstrip("%").strip()
        if not raw:
            continue
        try:
            v = Decimal(raw)
        except InvalidOperation:
            raise ValueError("Each pool percentage must be a number, for example 60") from None
        if v < 0 or v > 100:
            raise ValueError("Each pool percentage must be between 0 and 100")
        if v.as_tuple().exponent < -4:
            raise ValueError("Use at most four decimal places in a pool percentage")
        if v > 0:
            mix[pid] = v
    if not mix:
        raise ValueError("Put the money in at least one pool")
    total = sum(mix.values(), Decimal(0))
    if total != HUNDRED:
        raise ValueError(f"The pool percentages add up to {total.normalize():f}%; they must add up to 100%")
    return mix


def split(amount: Decimal, mix: dict[int, Decimal]) -> dict[int, Decimal]:
    """Split an amount by percentages to the cent; the remainder goes to the largest slice."""
    if not mix:
        return {}
    out = {p: (amount * pct / HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP) for p, pct in mix.items()}
    biggest = max(mix, key=lambda p: (mix[p], -p))
    out[biggest] += amount - sum(out.values(), Decimal(0))
    return out


def set_fund_mix(conn, fund_id: int, mix: dict[int, Decimal]) -> None:
    conn.execute("DELETE FROM fund_pool WHERE fund_id = %s", (fund_id,))
    for pid, pct in mix.items():
        conn.execute("INSERT INTO fund_pool (fund_id, pool_id, pct) VALUES (%s, %s, %s)", (fund_id, pid, pct))
    # fund.pool_id stays as the fund's main pool, for anything that still wants one.
    main = max(mix, key=lambda p: (mix[p], -p))
    conn.execute("UPDATE fund SET pool_id = %s WHERE id = %s", (main, fund_id))


def set_gift_slices(conn, gift_id: int, amount: Decimal, mix: dict[int, Decimal], custom: bool) -> None:
    conn.execute("DELETE FROM gift_pool WHERE gift_id = %s", (gift_id,))
    for pid, amt in split(amount, mix).items():
        conn.execute("INSERT INTO gift_pool (gift_id, pool_id, pct, amount) VALUES (%s, %s, %s, %s)",
                     (gift_id, pid, mix[pid], amt))
    conn.execute("UPDATE gift SET custom_allocation = %s WHERE id = %s", (custom, gift_id))


def set_distribution_slices(conn, dist_id: int, amount: Decimal, mix: dict[int, Decimal]) -> None:
    conn.execute("DELETE FROM distribution_pool WHERE distribution_id = %s", (dist_id,))
    for pid, amt in split(amount, mix).items():
        conn.execute("INSERT INTO distribution_pool (distribution_id, pool_id, amount) VALUES (%s, %s, %s)",
                     (dist_id, pid, amt))


def ensure_defaults(conn) -> None:
    """Fill in anything recorded before funds could use several pools.

    A fund with no mix gets 100% in its pool; a gift or distribution with no slices
    is split by its fund's default mix. Safe to run any number of times.
    """
    conn.execute("""
        INSERT INTO fund_pool (fund_id, pool_id, pct)
        SELECT f.id, f.pool_id, 100 FROM fund f
        WHERE f.pool_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM fund_pool fp WHERE fp.fund_id = f.id)
    """)
    mixes = all_mixes(conn)
    for g in _rows(conn, """
        SELECT g.id, g.fund_id, g.amount FROM gift g
        WHERE NOT EXISTS (SELECT 1 FROM gift_pool gp WHERE gp.gift_id = g.id)
    """):
        if mixes.get(g["fund_id"]):
            set_gift_slices(conn, g["id"], g["amount"], mixes[g["fund_id"]], custom=False)
    for d in _rows(conn, """
        SELECT x.id, x.fund_id, x.amount FROM distribution x
        WHERE NOT EXISTS (SELECT 1 FROM distribution_pool dp WHERE dp.distribution_id = x.id)
    """):
        if mixes.get(d["fund_id"]):
            set_distribution_slices(conn, d["id"], d["amount"], mixes[d["fund_id"]])


def positions(conn, fund_id: int) -> list[dict]:
    """The fund's position in each pool it has a default share in or has ever held:
    target %, latest value, shares or ownership, NAV, and its share of the fund's value.
    pending: invested since the last valuation; uninvested: received, still waiting to be invested."""
    out = _rows(conn, """
        WITH pools AS (
            SELECT pool_id FROM fund_pool WHERE fund_id = %(f)s
            UNION SELECT gp.pool_id FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id WHERE g.fund_id = %(f)s
            UNION SELECT v.pool_id FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
                  WHERE a.fund_id = %(f)s
        )
        SELECT p.id AS pool_id, p.name AS pool, p.unitized, fp.pct AS target,
               last.period_end, last.closing_balance, last.units, last.ownership, last.unit_value,
               CASE WHEN p.unitized THEN coalesce((SELECT market_value / nullif(total_units, 0) FROM pool_valuation x
                    WHERE x.pool_id = p.id ORDER BY x.period_end DESC LIMIT 1), %(nav)s) END AS nav,
               coalesce((SELECT sum(gp.amount) FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id
                         WHERE g.fund_id = %(f)s AND gp.pool_id = p.id), 0) AS gifts_in,
               coalesce((SELECT sum(amount) FROM gift_slice g WHERE g.fund_id = %(f)s AND g.pool_id = p.id
                         AND (last.period_end IS NULL OR g.entered_on > last.period_end)), 0) AS pending,
               coalesce((SELECT sum(amount) FROM gift_slice g WHERE g.fund_id = %(f)s AND g.pool_id = p.id
                         AND g.entered_on IS NULL), 0) AS uninvested
        FROM pools JOIN pool p ON p.id = pools.pool_id
        LEFT JOIN fund_pool fp ON fp.fund_id = %(f)s AND fp.pool_id = p.id
        LEFT JOIN LATERAL (
            SELECT v.period_end, v.unit_value, a.closing_balance, a.units, a.ownership
            FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
            WHERE a.fund_id = %(f)s AND v.pool_id = p.id ORDER BY v.period_end DESC LIMIT 1
        ) last ON TRUE
        ORDER BY fp.pct DESC NULLS LAST, p.name
    """, {"f": fund_id, "nav": INITIAL_NAV})
    total = sum((r["closing_balance"] or Decimal(0) for r in out), Decimal(0))
    for r in out:
        r["pending_units"] = r["pending"] / r["nav"] if r["unitized"] else None
        r["actual"] = ((r["closing_balance"] or Decimal(0)) / total * HUNDRED) if total else None
    return out


def value_history(conn, fund_id: int) -> list[dict]:
    """The fund's value at each date any of its pools was valued.

    Each pool's last value carries forward to dates when only other pools were valued,
    so a fund in a monthly and a quarterly pool still adds up. Flows and results are
    the fund's lines from the valuations on that date. uninvested is gift money the fund
    had received by then that wasn't in its pools yet, so total_value = the pools + that cash.
    """
    lines = _rows(conn, """
        SELECT v.pool_id, v.period_end, v.frequency, a.opening_balance, a.contributions, a.distributions, a.gain,
               a.closing_balance
        FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
        WHERE a.fund_id = %s ORDER BY v.period_end, v.pool_id
    """, (fund_id,))
    gifts = _rows(conn, "SELECT gift_date, amount FROM gift WHERE fund_id = %s", (fund_id,))
    slices = _rows(conn, "SELECT gift_date, entered_on, amount FROM gift_slice WHERE fund_id = %s", (fund_id,))
    last: dict[int, Decimal] = {}
    out: list[dict] = []
    for line in lines:
        if not out or out[-1]["period_end"] != line["period_end"]:
            out.append({"period_end": line["period_end"], "frequency": line["frequency"], "opening_balance": None,
                        "contributions": Decimal(0), "distributions": Decimal(0), "gain": Decimal(0)})
            out[-1]["opening_balance"] = sum(last.values(), Decimal(0))
        row = out[-1]
        if line["frequency"] == "monthly":
            row["frequency"] = "monthly"
        row["contributions"] += line["contributions"]
        row["distributions"] += line["distributions"]
        row["gain"] += line["gain"]
        last[line["pool_id"]] = line["closing_balance"]
        row["closing_balance"] = sum(last.values(), Decimal(0))
    for row in out:
        row["gifts_to_date"] = sum((g["amount"] for g in gifts if g["gift_date"] <= row["period_end"]), Decimal(0))
        row["uninvested"] = sum((s["amount"] for s in slices if s["gift_date"] <= row["period_end"]
                                 and (s["entered_on"] is None or s["entered_on"] > row["period_end"])), Decimal(0))
        row["total_value"] = row["closing_balance"] + row["uninvested"]
    return out


def uninvested(conn, *, pool_id: int | None = None, fund_id: int | None = None,
               donor_id: int | None = None) -> list[dict]:
    """Gift money received and not yet invested, by gift, for a pool, a fund or a donor."""
    return _rows(conn, """
        SELECT g.donation_id, g.gift_date, d.name AS donor, string_agg(DISTINCT f.number || ' ' || f.name, ', ') AS fund,
               sum(g.amount) AS amount
        FROM gift_slice g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
        WHERE g.entered_on IS NULL AND (%(p)s::int IS NULL OR g.pool_id = %(p)s)
          AND (%(f)s::int IS NULL OR g.fund_id = %(f)s) AND (%(d)s::int IS NULL OR g.donor_id = %(d)s)
        GROUP BY g.donation_id, g.gift_date, d.name ORDER BY g.gift_date, g.donation_id
    """, {"p": pool_id, "f": fund_id, "d": donor_id})


def release_counted(conn, pool_id: int) -> None:
    """After a valuation is deleted: gifts no saved valuation counts any more follow the invested date."""
    conn.execute("""
        UPDATE gift_pool gp SET counted_from_gift_date = FALSE FROM gift g
        WHERE g.id = gp.gift_id AND gp.pool_id = %s AND gp.counted_from_gift_date
          AND NOT EXISTS (SELECT 1 FROM pool_valuation v WHERE v.pool_id = gp.pool_id AND v.period_end >= g.gift_date)
    """, (pool_id,))
