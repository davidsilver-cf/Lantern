"""The Campfire journals for pledges: the pledge itself, then the monthly discount unwind.

Dave's rules: a pledge is booked when it is made; installments due more than a year out
are discounted to present value (ASC 958-310) at the rate fixed on the pledge date, and
the discount unwinds into contribution revenue; posting is a button.

    pledge made     Dr Pledges receivable (face)        per fund
                    Cr Discount on pledges (face - PV)  per fund
                    Cr Contributions (PV)               per fund
    each month      Dr Discount on pledges              per pledge and fund
                    Cr Contributions

Campfire collects the pledge through its contract invoices. The "Pledge installment"
product's invoice and revenue accounts are both 12500, so an invoice moves its amount
from Pledges receivable to Accounts receivable, and Campfire's own revenue entries net
to nothing in 12500. Lantern books the receivable and the revenue once, here, and
never posts the payments.

Every line carries the donor's Campfire customer, the fund, restriction and Contribution
activity tags. No pool tag: the money isn't in a pool until it is paid and invested.

A pledge carries its donor's restriction, or each fund's own (app/restrictions.py).

Time restriction (Dave, 2026-12-27): a pledge without donor restrictions can't be
spent until it is paid, so its revenue, discount and unwind are tagged "With Donor
Restrictions - Temporary". A restricted pledge keeps its own tag. As each
payment is recorded, a monthly release entry moves it to "Without Donor Restrictions":

    payment         Dr Released from restriction  (tag: temporary)   per fund
                    Cr Released from restriction  (tag: without)
"""

from __future__ import annotations

import calendar
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from . import fund_allocations, pledge_split
from .campfire import CampfireClient
from .journals import CENT, JE_PATH, Entry, JournalError, Line, resolve_accounts
from .posting import line_tags

PROCESS = "contribution"


class NotPostable(JournalError):
    pass


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def month_end(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def discount_at(pledge: dict, installments: list[dict], at: date) -> Decimal:
    """Discount still to unwind on `at`. An installment due within a year of the pledge date
    was never discounted; the others unwind by effective interest until they fall due."""
    rate = Decimal(pledge["discount_rate"])
    if rate == 0:
        return Decimal("0.00")
    total = Decimal(0)
    for r in installments:
        due, amount = r["due_date"], Decimal(r["amount"])
        if (due - pledge["pledge_date"]).days <= 365 or due <= at:
            continue
        years = Decimal((due - max(at, pledge["pledge_date"])).days) / Decimal(365)
        pv = (amount / (Decimal(1) + rate) ** years).quantize(CENT, rounding=ROUND_HALF_UP)
        total += amount - pv
    return total


def load(conn, pledge_id: int) -> dict:
    found = _rows(conn, """
        SELECT p.*, d.name AS donor, d.demo, d.campfire_customer_id
        FROM pledge p JOIN donor d ON d.id = p.donor_id WHERE p.id = %s
    """, (pledge_id,))
    if not found:
        raise JournalError(f"No pledge {pledge_id}")
    p = found[0]
    p["schedule"] = _rows(conn, "SELECT seq, due_date, amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq",
                          (pledge_id,))
    p["funds"] = pledge_split.funds(conn, pledge_id)
    return p


def blocker(p: dict) -> str | None:
    if p["demo"]:
        return "Sample pledges never post to Campfire."
    if not p["campfire_customer_id"]:
        return "Link the donor to a Campfire customer first, on the donor's page."
    return None


UNRESTRICTED = "board"  # the restriction tagged "Without Donor Restrictions"


def pledge_restriction(restriction: str) -> str:
    """The net asset class a pledge's revenue goes in: time-restricted until paid when the pledge
    has no donor restriction, otherwise the pledge's own."""
    return "temporary" if restriction == UNRESTRICTED else restriction


def pledge_tags(conn, fund: dict, extra: list[int]) -> list[int]:
    """fund is a pledge_split.funds() row."""
    return line_tags(conn, fund["fund_id"], with_pool=False, restriction=pledge_restriction(fund["restriction"])) + extra


def _act(conn) -> tuple[str, int | None]:
    act = _rows(conn, "SELECT * FROM activity_tag WHERE process = %s", (PROCESS,))
    return (act[0]["name"], act[0]["campfire_tag_id"]) if act else ("Contribution", None)


def _roles(conn) -> dict:
    return {r["role"]: r for r in _rows(conn, "SELECT * FROM account_role")}


def build_entry(conn, pledge_id: int) -> Entry:
    p = load(conn, pledge_id)
    roles = _roles(conn)
    act_name, act_tag = _act(conn)
    tags_extra = [act_tag] if act_tag else []
    face = Decimal(p["total_amount"]).quantize(CENT)
    discount = discount_at(p, p["schedule"], p["pledge_date"])
    pcts = [(f["fund_id"], f["pct"]) for f in p["funds"]]
    faces = dict(fund_allocations.split(face, pcts))
    discs = dict(fund_allocations.split(discount, pcts)) if discount else {}
    e = Entry(PROCESS, act_name, act_tag, p["pledge_date"],
              f'Pledge {p["id"]} from {p["donor"]}: {face:,.2f} over {p["installments"]} {p["frequency"]} installments',
              f"pledge-{pledge_id}")

    def add(f, role, debit, credit):
        a = roles[role]
        e.lines.append(Line(f["fund_id"], f["fund"], role, a["number"] or "", a["name"] or "", debit, credit,
                            pledge_tags(conn, f, tags_extra)))

    for f in p["funds"]:
        d = discs.get(f["fund_id"], Decimal(0))
        add(f, "pledges_receivable", faces[f["fund_id"]], Decimal(0))
        if d:
            add(f, "pledge_discount", Decimal(0), d)
        add(f, "contributions", Decimal(0), faces[f["fund_id"]] - d)
    posted = _rows(conn, "SELECT * FROM pledge_journal WHERE pledge_id = %s", (pledge_id,))
    if posted:
        e.status, e.campfire_je_id, e.error = posted[0]["status"], posted[0]["campfire_je_id"], posted[0]["error"]
    return e


def payload(e: Entry, entity_id: int, ids: dict, customers: list[int], ref: str, ext: str) -> dict:
    lines = []
    for n, (l, customer) in enumerate(zip(e.lines, customers), 1):
        line = {"account": ids[(l.role, l.account_number)], "vendor": customer,
                "bank_description": f"{l.fund} · {e.name}", "external_id": f"lantern-{ext}-{n}",
                "tags": [{"id": t} for t in l.tags]}
        if l.debit:
            line["debit_amount_native"] = str(l.debit)
        else:
            line["credit_amount_native"] = str(l.credit)
        lines.append(line)
    return {"type": "journal_entry", "date": e.date.isoformat(), "currency": "USD", "entity": entity_id,
            "memo": e.memo, "ref_number": ref, "custom_field_endowment_process": e.name,
            "custom_field_endowment_execution_id": e.execution_id, "transactions": lines}


def post(conn, client: CampfireClient, pledge_id: int, campfire_accounts: list[dict], entity_id: int) -> Entry:
    """Post the pledge's journal once. Returns it with its status."""
    p = load(conn, pledge_id)
    if why := blocker(p):
        raise NotPostable(why)
    e = build_entry(conn, pledge_id)
    if e.status is not None:
        return e
    ids = resolve_accounts(campfire_accounts, [e])
    if conn.execute("INSERT INTO pledge_journal (pledge_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (pledge_id,)).rowcount != 1:
        e.status = "posting"
        return e
    customers = [int(p["campfire_customer_id"])] * len(e.lines)
    resp = client.post(JE_PATH, json=payload(e, entity_id, ids, customers, f"LP{pledge_id}", f"p{pledge_id}"))
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE pledge_journal SET status = 'posted', campfire_je_id = %s, posted_at = now() "
                     "WHERE pledge_id = %s", (e.campfire_je_id, pledge_id))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        conn.execute("DELETE FROM pledge_journal WHERE pledge_id = %s", (pledge_id,))
    return e


# ---------- the monthly discount unwind ----------

def last_unwind(conn) -> date | None:
    found = _rows(conn, "SELECT max(through_date) AS d FROM pledge_unwind")
    return found[0]["d"] if found else None


def build_unwind(conn, through: date) -> tuple[Entry, list[int], list[dict]]:
    """One entry for every posted pledge's discount earned since its last unwind, up to `through`.
    Returns the entry, each line's Campfire customer, and the per-pledge amounts."""
    act_name, act_tag = _act(conn)
    tags_extra = [act_tag] if act_tag else []
    roles = _roles(conn)
    e = Entry(PROCESS, act_name, act_tag, through, f"Pledge discount unwind through {through:%B %-d, %Y}",
              f"pledge-unwind-{through.isoformat()}")
    customers, parts = [], []
    pledges = _rows(conn, """SELECT p.id FROM pledge p JOIN pledge_journal j ON j.pledge_id = p.id
                             WHERE j.status = 'posted' AND p.discount_rate > 0 AND p.pledge_date < %s ORDER BY p.id""",
                    (through,))
    for row in pledges:
        p = load(conn, row["id"])
        prev = _rows(conn, "SELECT max(through_date) AS d FROM pledge_unwind_line WHERE pledge_id = %s", (p["id"],))[0]["d"]
        start = prev or p["pledge_date"]
        if start >= through:
            continue
        amount = discount_at(p, p["schedule"], start) - discount_at(p, p["schedule"], through)
        if amount <= 0:
            continue
        parts.append({"pledge_id": p["id"], "donor": p["donor"], "from_date": start, "through_date": through,
                      "amount": amount})
        for fund_id, a in fund_allocations.split(amount, [(f["fund_id"], f["pct"]) for f in p["funds"]]):
            fund = next(f for f in p["funds"] if f["fund_id"] == fund_id)
            tags = pledge_tags(conn, fund, tags_extra)
            for role, dr, cr in (("pledge_discount", a, Decimal(0)), ("contributions", Decimal(0), a)):
                acct = roles[role]
                e.lines.append(Line(fund_id, fund["fund"], role, acct["number"] or "", acct["name"] or "", dr, cr, tags))
                customers.append(int(p["campfire_customer_id"]))
    return e, customers, parts


def unwind_blocker(conn, through: date, today: date) -> str | None:
    last = last_unwind(conn)
    if through > month_end(today):
        return "Pick a month that has started."
    if last and through <= last:
        return f"The discount is already unwound through {last:%B %-d, %Y}."
    return None


def post_unwind(conn, client: CampfireClient, through: date, campfire_accounts: list[dict], entity_id: int,
                today: date) -> Entry:
    if why := unwind_blocker(conn, through, today):
        raise NotPostable(why)
    e, customers, parts = build_unwind(conn, through)
    if not e.lines:
        raise NotPostable("No posted pledge has discount to unwind in that period.")
    ids = resolve_accounts(campfire_accounts, [e])
    unwind_id = conn.execute("INSERT INTO pledge_unwind (through_date) VALUES (%s) ON CONFLICT DO NOTHING RETURNING id",
                             (through,)).fetchone()
    if unwind_id is None:
        e.status = "posting"
        return e
    unwind_id = unwind_id[0]
    resp = client.post(JE_PATH, json=payload(e, entity_id, ids, customers, f"LPU{through:%Y%m}", f"pu{through:%Y%m%d}"))
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE pledge_unwind SET status = 'posted', campfire_je_id = %s, posted_at = now() WHERE id = %s",
                     (e.campfire_je_id, unwind_id))
        for x in parts:
            conn.execute("INSERT INTO pledge_unwind_line (unwind_id, pledge_id, from_date, through_date, amount) "
                         "VALUES (%s, %s, %s, %s, %s)", (unwind_id, x["pledge_id"], x["from_date"], x["through_date"],
                                                         x["amount"]))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        conn.execute("DELETE FROM pledge_unwind WHERE id = %s", (unwind_id,))
    return e


def history(conn) -> list[dict]:
    return _rows(conn, """SELECT u.*, coalesce(sum(l.amount), 0) AS amount, count(l.pledge_id) AS pledges
                          FROM pledge_unwind u LEFT JOIN pledge_unwind_line l ON l.unwind_id = u.id
                          GROUP BY u.id ORDER BY u.through_date DESC""")


# ---------- releasing paid pledges from time restriction ----------

def build_release(conn, through: date) -> tuple[Entry, list[int], list[dict]]:
    """One entry releasing every recorded payment, up to `through`, on a posted pledge
    without donor restrictions that hasn't been released yet. Returns the entry, each line's
    Campfire customer and the payments."""
    act_name, act_tag = _act(conn)
    tags_extra = [act_tag] if act_tag else []
    acct = _roles(conn)["releases"]
    e = Entry(PROCESS, act_name, act_tag, through,
              f"Pledge payments released from time restriction through {through:%B %-d, %Y}",
              f"pledge-release-{through.isoformat()}")
    parts = _rows(conn, """
        SELECT g.id AS gift_id, g.pledge_id, g.gift_date, g.amount, g.fund_id, f.number || ' ' || f.name AS fund,
               d.name AS donor, d.campfire_customer_id
        FROM gift g JOIN pledge p ON p.id = g.pledge_id JOIN pledge_journal j ON j.pledge_id = p.id
        JOIN fund f ON f.id = g.fund_id JOIN donor d ON d.id = p.donor_id
        LEFT JOIN pledge_fund pf ON pf.pledge_id = p.id AND pf.fund_id = g.fund_id
        WHERE j.status = 'posted' AND coalesce(pf.restriction, g.restriction, f.restriction) = %s AND g.gift_date <= %s AND g.amount > 0
          AND NOT EXISTS (SELECT 1 FROM pledge_release_line r WHERE r.gift_id = g.id)
        ORDER BY g.gift_date, g.id
    """, (UNRESTRICTED, through))
    customers = []
    for x in parts:
        a = Decimal(x["amount"]).quantize(CENT)
        for restriction, dr, cr in (("temporary", a, Decimal(0)), (UNRESTRICTED, Decimal(0), a)):
            e.lines.append(Line(x["fund_id"], x["fund"], "releases", acct["number"] or "", acct["name"] or "", dr, cr,
                                line_tags(conn, x["fund_id"], with_pool=False, restriction=restriction) + tags_extra))
            customers.append(int(x["campfire_customer_id"]))
    return e, customers, parts


def last_release(conn) -> date | None:
    found = _rows(conn, "SELECT max(through_date) AS d FROM pledge_release")
    return found[0]["d"] if found else None


def release_blocker(conn, through: date, today: date) -> str | None:
    last = last_release(conn)
    if through > month_end(today):
        return "Pick a month that has started."
    if last and through <= last:
        return f"Payments are already released through {last:%B %-d, %Y}."
    return None


def post_release(conn, client: CampfireClient, through: date, campfire_accounts: list[dict], entity_id: int,
                 today: date) -> Entry:
    if why := release_blocker(conn, through, today):
        raise NotPostable(why)
    e, customers, parts = build_release(conn, through)
    if not e.lines:
        raise NotPostable("No payment on a pledge without donor restrictions is waiting to be released.")
    ids = resolve_accounts(campfire_accounts, [e])
    release_id = conn.execute("INSERT INTO pledge_release (through_date) VALUES (%s) ON CONFLICT DO NOTHING "
                              "RETURNING id", (through,)).fetchone()
    if release_id is None:
        e.status = "posting"
        return e
    release_id = release_id[0]
    resp = client.post(JE_PATH, json=payload(e, entity_id, ids, customers, f"LPR{through:%Y%m}",
                                             f"pr{through:%Y%m%d}"))
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE pledge_release SET status = 'posted', campfire_je_id = %s, posted_at = now() WHERE id = %s",
                     (e.campfire_je_id, release_id))
        for x in parts:
            conn.execute("INSERT INTO pledge_release_line (release_id, gift_id, pledge_id, amount) VALUES (%s, %s, %s, %s)",
                         (release_id, x["gift_id"], x["pledge_id"], x["amount"]))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        conn.execute("DELETE FROM pledge_release WHERE id = %s", (release_id,))
    return e


def release_history(conn) -> list[dict]:
    return _rows(conn, """SELECT r.*, coalesce(sum(l.amount), 0) AS amount,
                                 count(DISTINCT coalesce(g.donation_id, g.id)) AS payments
                          FROM pledge_release r LEFT JOIN pledge_release_line l ON l.release_id = r.id
                          LEFT JOIN gift g ON g.id = l.gift_id
                          GROUP BY r.id ORDER BY r.through_date DESC""")
