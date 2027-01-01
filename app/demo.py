"""Demo data for Pool 1: five funds invested in VSMGX from January 2022.

"Load demo data" fills Pool 1 with donors, gifts, yearly spending distributions and a
monthly valuation for every month since 1/1/2022. Each month's ending value follows the
actual monthly total return of the Vanguard LifeStrategy 60/40 Fund (VSMGX, formerly
LifeStrategy Moderate Growth), with dividends as income, capital gain distributions as
realized gain, and an advisory fee and custody fee taken out.

Every row it makes is marked demo = TRUE, and "Clear demo data" removes only those rows.
Nothing here calls Campfire. app/demo_campfire.py posts the demo months from 2024 on, when asked.

Real gifts can share the pool (Dave, 2027-01-01): demo months stop before the month the first real
money went in, so that money buys in at the last demo NAV and shares in every valuation after.
"""

from __future__ import annotations

import calendar
import json
import random
from datetime import date, datetime, time, timezone
from decimal import ROUND_HALF_UP, Decimal

from . import allocations

D = Decimal
POOL_NAME = "Pool 1"
START = date(2022, 1, 1)
FUND_COUNT = 5

# VSMGX monthly total returns (dividends reinvested), in percent.
# 2022-01 to 2026-06: PortfoliosLab monthly returns table. 2026-07 to 2026-11: month-end
# closes on Yahoo Finance (no distribution in those months). 2022 is the drawdown year (-16.0%).
RETURNS = {
    2022: [-3.64, -2.10, 0.00, -6.16, 0.34, -5.68, 5.28, -3.55, -7.25, 3.39, 6.38, -3.23],
    2023: [5.69, -2.72, 2.62, 0.97, -0.96, 3.37, 2.23, -1.95, -3.43, -2.23, 7.03, 4.74],
    2024: [-0.30, 2.20, 2.25, -2.96, 3.15, 1.23, 2.20, 1.94, 1.90, -2.19, 2.81, 2.06],
    2025: [2.11, 0.38, -2.21, 0.92, 3.28, 3.28, 0.51, 2.17, 2.53, 1.48, 0.28, 0.57],
    2026: [2.08, 1.76, -4.73, 5.76, 3.01, 0.13, -0.92, 1.86, -1.80, -0.19, -1.48],
}
# Capital gain distributions paid each December, as a share of the pool (realized gain).
DECEMBER_CAP_GAINS = {2022: D("0.0030"), 2023: D("0.0040"), 2024: D("0.0650"), 2025: D("0.0200")}
QUARTER_INCOME = D("0.0058")      # dividends paid at each quarter end, about 2.3% a year
ADVISORY_FEE = D("0.0030") / 4    # 0.30% a year, billed quarterly
SPEND_RATE = D("0.045")           # yearly spending distribution each July

POOL_DETAILS = {
    "manager_name": "Vanguard",
    "category": "Global Moderate Allocation",
    "style_box": "large_blend",
    "risk": "average",
    "fund_inception": date(1994, 9, 30),
    "share_class_inception": date(1994, 9, 30),
    "expense_gross": D("0.0010"),
    "expense_net": D("0.0010"),
}

DONORS = [
    ("The Hartwell Family Foundation", "organization"), ("Margaret & Thomas Ellison", "household"),
    ("Dr. Anita Patel", "individual"), ("Harold Whitcomb", "individual"),
    ("James & Linda Okafor", "household"), ("Lakeside Community Trust", "organization"),
    ("Eleanor Vance", "individual"), ("Samuel Kim", "individual"),
    ("Ruth & David Feldman", "household"), ("Grace Holloway", "individual"),
]
# Donor restrictions (Dave, 2026-12-30): name -> [(from this date, restriction, what it's for)]. The last
# one is on the donor record. A gift takes the one in force on its date, so a donor who changed
# (the Ellisons) shows older gifts unchanged. Donors not listed take each fund's own.
RESTRICTIONS = {
    "Margaret & Thomas Ellison": [(date(2022, 1, 1), "temporary", "Nursing scholarships, first five years"),
                                  (date(2025, 7, 1), "permanent", "Nursing scholarships, held in perpetuity")],
    "The Reyes Family Foundation": [(date(2022, 1, 1), "permanent", "Corpus held in perpetuity")],
    "Harold Whitcomb": [(date(2022, 1, 1), "temporary", "Library acquisitions")],
    "Dr. Anita Patel": [(date(2022, 1, 1), "board", None)],
}
FOUNDING = [D("3000000"), D("2000000"), D("750000"), D("500000"), D("1500000")]
GIFT_SIZES = [1000, 2500, 5000, 10000, 25000, 50000, 100000]


class DemoError(Exception):
    pass


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _cents(x) -> Decimal:
    return D(x).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def months(today: date) -> list[tuple[int, int]]:
    """Every month from January 2022 that has ended and has a return."""
    out = []
    for y in sorted(RETURNS):
        for m, _ in enumerate(RETURNS[y], 1):
            if date(y, m, calendar.monthrange(y, m)[1]) < today:
                out.append((y, m))
    return out


def status(conn) -> dict:
    counts = _rows(conn, """
        SELECT (SELECT count(*) FROM donor WHERE demo) AS donors,
               (SELECT count(*) FROM gift WHERE demo) AS gifts,
               (SELECT count(*) FROM distribution WHERE demo) AS distributions,
               (SELECT count(*) FROM pool_valuation WHERE demo) AS valuations
    """)[0]
    counts["loaded"] = any(counts.values())
    return counts


def _pool(conn) -> dict:
    found = _rows(conn, "SELECT * FROM pool WHERE name = %s", (POOL_NAME,))
    if not found:
        raise DemoError(f"There is no pool named {POOL_NAME}.")
    return found[0]


def _funds(conn, pool_id: int) -> list[dict]:
    funds = _rows(conn, "SELECT id, number, name FROM fund WHERE pool_id = %s AND restriction <> 'pass_through' "
                        "ORDER BY number LIMIT %s", (pool_id, FUND_COUNT))
    if len(funds) < FUND_COUNT:
        more = _rows(conn, "SELECT id, number, name FROM fund WHERE restriction <> 'pass_through' AND id <> ALL(%s) "
                           "ORDER BY number LIMIT %s", ([f["id"] for f in funds], FUND_COUNT - len(funds)))
        funds += more
    if len(funds) < FUND_COUNT:
        raise DemoError(f"Demo data needs {FUND_COUNT} funds.")
    return funds


def set_restrictions(conn) -> None:
    """Put the demo restrictions on the demo donors and their gifts."""
    for name, steps in RESTRICTIONS.items():
        conn.execute("UPDATE donor SET restriction = %s, restriction_note = %s WHERE demo AND name = %s",
                     (steps[-1][1], steps[-1][2], name))
        for start, restriction, note in steps:
            conn.execute("""UPDATE gift g SET restriction = %s, restriction_note = %s FROM donor d
                            WHERE d.id = g.donor_id AND g.demo AND d.demo AND d.name = %s AND g.gift_date >= %s""",
                         (restriction, note, name, start))
    conn.execute("UPDATE gift g SET restriction = f.restriction FROM fund f "
                 "WHERE f.id = g.fund_id AND g.demo AND g.restriction IS NULL")
    conn.execute("INSERT INTO app_setting (key, value) VALUES ('demo_restrictions', 'set') ON CONFLICT (key) DO NOTHING")


def backfill_restrictions(conn) -> None:
    """Once: demo data loaded before restrictions existed gets them too."""
    if status(conn)["loaded"] and not _rows(conn, "SELECT 1 FROM app_setting WHERE key = 'demo_restrictions'"):
        set_restrictions(conn)


def _at(d: date) -> datetime:
    return datetime.combine(d, time(15, 0), tzinfo=timezone.utc)


def load(conn, today: date | None = None) -> dict:
    """Fill Pool 1 with demo data. Run it inside one transaction."""
    from . import staff  # staff imports this module

    today = today or date.today()
    if status(conn)["loaded"]:
        raise DemoError("Demo data is already loaded. Clear it first to load it again.")
    pool = _pool(conn)
    pid = pool["id"]
    if _rows(conn, "SELECT 1 FROM pool_valuation WHERE pool_id = %s LIMIT 1", (pid,)):
        raise DemoError(f"{POOL_NAME} already has valuations. Demo data only loads into an empty pool.")
    first_real = _rows(conn, """
        SELECT min(on_date) AS d FROM (
            SELECT entered_on AS on_date FROM gift_slice WHERE pool_id = %s
            UNION ALL
            SELECT x.created_at::date FROM distribution_pool dp JOIN distribution x ON x.id = dp.distribution_id
            WHERE dp.pool_id = %s AND x.status = 'approved') m
    """, (pid, pid))[0]["d"]
    span = months(min(today, first_real) if first_real else today)
    if not span:
        raise DemoError(f"{POOL_NAME} has money of your own from before the demo months, so demo data can't load around it.")
    funds = _funds(conn, pid)
    rng = random.Random(2022)

    backup = {k: (str(pool[k]) if pool[k] is not None else None) for k in POOL_DETAILS}
    conn.execute("INSERT INTO app_setting (key, value) VALUES ('demo_pool_backup', %s) "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (json.dumps({"pool_id": pid, "details": backup}),))
    sets = ", ".join(f"{k} = COALESCE({k}, %s)" for k in POOL_DETAILS)
    conn.execute(f"UPDATE pool SET {sets} WHERE id = %s", (*POOL_DETAILS.values(), pid))

    donors = [conn.execute(
        "INSERT INTO donor (kind, name, email, notes, demo) VALUES (%s, %s, %s, %s, TRUE) RETURNING id",
        (kind, name, name.split()[0].lower().strip(".") + "@example.org", "Demo donor")).fetchone()[0]
        for name, kind in DONORS]

    def gift(donor_id, fund_id, when, amount, method):
        amount = _cents(amount)
        gid = conn.execute("""
            INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, memo, demo, created_at)
            VALUES (%s, %s, %s, %s, %s, 'Demo gift', TRUE, %s) RETURNING id
        """, (donor_id, fund_id, when, amount, method, _at(when))).fetchone()[0]
        conn.execute("UPDATE gift SET receipt_number = %s WHERE id = %s", (f"R-{when.year}-{gid:05d}", gid))
        allocations.set_gift_slices(conn, gid, amount, {pid: D(100)}, True)
        return amount

    def distribution(fund, when, amount):
        amount = _cents(amount)
        did = conn.execute("""
            INSERT INTO distribution (fund_id, amount, purpose, payee, requested_by, status, demo,
                                      created_at, submitted_at)
            VALUES (%s, %s, %s, %s, 'Demo data', 'approved', TRUE, %s, %s) RETURNING id
        """, (fund["id"], amount, f"FY{when.year + 1} spending distribution", f"{fund['name']} program",
              _at(when), _at(when))).fetchone()[0]
        allocations.set_distribution_slices(conn, did, amount, {pid: D(100)})
        return amount

    value = D(0)
    totals = {"gifts": D(0), "distributions": D(0)}
    for y, m in span:
        last = calendar.monthrange(y, m)[1]
        end = date(y, m, last)
        r = D(str(RETURNS[y][m - 1])) / 100
        flows = []  # (amount, days invested / days in month)
        if (y, m) == (2022, 1):
            for i, (fund, amt) in enumerate(zip(funds, FOUNDING)):
                d = date(2022, 1, 3 + 2 * i)
                flows.append((gift(donors[i], fund["id"], d, amt, "wire"), (last - d.day + 1) / last))
        else:
            n = rng.randint(1, 3) + (2 if m == 12 else 0)
            for _ in range(n):
                amt = rng.choice(GIFT_SIZES) * (2 if m == 12 and rng.random() < .3 else 1)
                d = date(y, m, rng.randint(2, last - 1))
                method = "wire" if amt >= 50000 else rng.choice(["check", "check", "cash"])
                flows.append((gift(rng.choice(donors), rng.choice(funds)["id"], d, amt, method),
                              (last - d.day + 1) / last))
        if m == 7:
            june = _rows(conn, """
                SELECT a.fund_id, a.closing_balance FROM pool_allocation a JOIN pool_valuation v ON v.id = a.valuation_id
                WHERE v.pool_id = %s AND v.period_end = %s
            """, (pid, date(y, 6, 30)))
            by_fund = {f["id"]: f for f in funds}
            for a in june:
                if a["fund_id"] in by_fund:
                    d = date(y, 7, 15)
                    amt = distribution(by_fund[a["fund_id"]], d, a["closing_balance"] * SPEND_RATE)
                    flows.append((-amt, 17 / 31))
        for amt, _ in flows:
            totals["gifts" if amt > 0 else "distributions"] += abs(amt)
        base = value + sum((a for a, _ in flows), D(0))
        income = _cents(base * QUARTER_INCOME) if m % 3 == 0 else D(0)
        realized = _cents(base * DECEMBER_CAP_GAINS.get(y, D(0))) if m == 12 else D(0)
        mfee = _cents(base * ADVISORY_FEE) if m % 3 == 0 else D(0)
        ofee = _cents(D(rng.randint(250, 450)))
        grown = value * (1 + r) + sum((a * (1 + r * D(str(round(frac, 4)))) for a, frac in flows), D(0))
        mv = _cents(grown - mfee - ofee)
        result, _ = staff.compute_valuation(conn, pool, end, mv, mfee, ofee, realized, income, "monthly")
        staff.save_valuation(conn, pid, end, "monthly", mv, result,
                             f"Demo: VSMGX total return {RETURNS[y][m - 1]:+.2f}%", demo=True)
        value = mv
    set_restrictions(conn)
    return {"funds": [f'{f["number"]} {f["name"]}' for f in funds], "months": len(span),
            "value": value, **totals}


def clear(conn) -> dict:
    """Remove every demo row and put Pool 1's details back. Run it inside one transaction."""
    before = status(conn)
    if _rows(conn, "SELECT 1 FROM valuation_journal j JOIN pool_valuation v ON v.id = j.valuation_id "
                   "WHERE v.demo LIMIT 1"):
        raise DemoError("Demo data is in Campfire. Remove it there first, on the Demo data in Campfire page.")
    later = _rows(conn, """
        SELECT p.name FROM pool_valuation v JOIN pool p ON p.id = v.pool_id
        WHERE NOT v.demo AND v.period_end > (SELECT min(period_end) FROM pool_valuation d
                                             WHERE d.demo AND d.pool_id = v.pool_id) LIMIT 1
    """)
    if later:
        raise DemoError(f"{later[0]['name']} has valuations of your own after the demo ones. "
                        "Delete those first, since they were figured on top of the demo data.")
    conn.execute("DELETE FROM pool_valuation WHERE demo")
    conn.execute("DELETE FROM gift WHERE demo")
    conn.execute("DELETE FROM distribution WHERE demo")
    conn.execute("""DELETE FROM donor d WHERE d.demo
                    AND NOT EXISTS (SELECT 1 FROM gift g WHERE g.donor_id = d.id)
                    AND NOT EXISTS (SELECT 1 FROM pledge p WHERE p.donor_id = d.id)""")
    conn.execute("DELETE FROM app_setting WHERE key = 'demo_restrictions'")
    saved = _rows(conn, "SELECT value FROM app_setting WHERE key = 'demo_pool_backup'")
    if saved:
        info = json.loads(saved[0]["value"])
        sets = ", ".join(f"{k} = %s" for k in POOL_DETAILS)
        conn.execute(f"UPDATE pool SET {sets} WHERE id = %s",
                     (*[info["details"].get(k) for k in POOL_DETAILS], info["pool_id"]))
        conn.execute("DELETE FROM app_setting WHERE key = 'demo_pool_backup'")
    return before
