"""Journal entries for a pool valuation: one per type, posted straight by fund.

A valuation's result is already allocated to funds (pool_allocation), so each
type becomes one balanced entry with a pair of lines per fund:

    income          Dr Investments      Cr Investment income
    realized_gl     Dr Investments      Cr Realized gain/loss
    unrealized_gl   Dr Investments      Cr Unrealized gain/loss
    management_fee  Dr Management fees  Cr Investments
    other_fees      Dr Other fees       Cr Investments

A negative amount (a loss, or negative income) swaps the sides. Every line
carries the fund, pool, activity and restriction tags. The entry carries the
custom fields endowment_process (the type's name) and endowment_execution_id
(the valuation), so the field and the activity tag always match.

Posting records each type in valuation_journal before calling Campfire, so a
type is never posted twice; one stuck at 'posting' has to be checked by hand.

Demo valuations (Dave, 2027-01-01) post from their own page, app/demo_campfire.py: an
opening balance at DEMO_OPENING, then every later month. Those months also get one entry per
demo gift, carrying its donor's (dummy) Campfire customer, and a distribution entry by fund.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import httpx

from .campfire import CampfireClient
from .posting import line_tags

JE_PATH = "/coa/api/journal_entry"
CENT = Decimal("0.01")

# process -> (allocation column, account debited when positive, account credited when positive)
TYPES = {
    "income": ("income", "investments", "investment_income"),
    "realized_gl": ("realized_gl", "investments", "realized_gl"),
    "unrealized_gl": ("unrealized_gl", "investments", "unrealized_gl"),
    "management_fee": ("management_fee", "mgmt_fees", "investments"),
    "other_fees": ("other_fees", "other_fees", "investments"),
}
# Only for demo months: what was spent from the pool.
DEMO_TYPES = {
    "distribution": ("distributions", "distributions", "investments"),
}
DEMO_OPENING = date(2023, 12, 31)
OPENING = "opening"
NET_ASSETS = {"permanent": "na_perpetual", "temporary": "na_temporary", "board": "na_without"}
# Accounts that exist in Campfire without a number are found by subtype.
SUBTYPE_FOR_ROLE = {"realized_gl": "REALIZED_GAIN_LOSS", "unrealized_gl": "UNREALIZED_GAIN_LOSS"}


class JournalError(Exception):
    pass


@dataclass
class Line:
    fund_id: int | None  # None: money Campfire holds under no fund
    fund: str
    role: str
    account_number: str
    account_name: str
    debit: Decimal
    credit: Decimal
    tags: list[int]
    restriction: str | None = None  # the net asset class, where a page shows it
    pool: str | None = None  # the pool the line is about, when it has one
    labels: dict = field(default_factory=dict)  # tag names for the page (posting.label_tags)


@dataclass
class Entry:
    process: str
    name: str  # endowment_process value and activity tag name
    activity_tag: int | None
    date: object
    memo: str
    execution_id: str
    lines: list[Line] = field(default_factory=list)
    donor: str | None = None  # a demo gift's donor, and their Campfire customer once it exists
    customer_id: int | None = None
    status: str | None = None
    campfire_je_id: int | None = None
    error: str | None = None

    @property
    def total(self) -> Decimal:
        return sum((l.debit for l in self.lines), Decimal(0))


def execution_id(valuation_id: int) -> str:
    return f"valuation-{valuation_id}"


def build_entries(conn, valuation_id: int) -> list[Entry]:
    from .staff import pool_accounts, rows  # staff imports this module

    val = rows(conn, """
        SELECT v.*, p.name AS pool FROM pool_valuation v JOIN pool p ON p.id = v.pool_id WHERE v.id = %s
    """, (valuation_id,))
    if not val:
        raise JournalError(f"No valuation {valuation_id}")
    val = val[0]
    if val["demo"] and val["period_end"] < DEMO_OPENING:
        return []
    accounts = {a["role"]: a for a in rows(conn, "SELECT * FROM account_role")}
    accounts |= {a["role"]: a for a in pool_accounts(conn, val["pool_id"])}
    activity = {r["process"]: r for r in rows(conn, "SELECT * FROM activity_tag")}
    posted = {r["process"]: r for r in rows(conn, "SELECT * FROM valuation_journal WHERE valuation_id = %s",
                                            (valuation_id,))}
    allocs = rows(conn, """
        SELECT a.*, f.number || ' ' || f.name AS fund, f.restriction FROM pool_allocation a JOIN fund f ON f.id = a.fund_id
        WHERE a.valuation_id = %s ORDER BY f.number
    """, (valuation_id,))
    entries = []
    types = TYPES
    if val["demo"] and val["period_end"] == DEMO_OPENING:
        types = {OPENING: ("closing_balance", "investments", None)}
        activity[OPENING] = {"name": "Opening Balance", "campfire_tag_id": None}
    elif val["demo"]:
        types = DEMO_TYPES | TYPES
        entries = demo_gifts(conn, val, accounts, activity["contribution"])
        for e in entries:
            if p := posted.get(e.process):
                e.status, e.campfire_je_id, e.error = p["status"], p["campfire_je_id"], p["error"]
    for process, (column, dr_role, cr_role) in types.items():
        act = activity.get(process, {"name": process, "campfire_tag_id": None})
        e = Entry(process, act["name"], act["campfire_tag_id"], val["period_end"],
                  f'{"Demo: " if val["demo"] else ""}{val["pool"]} {act["name"]} '
                  f'{"at" if process == OPENING else "for the period ended"} {val["period_end"]}',
                  execution_id(valuation_id))
        for a in allocs:
            amount = Decimal(a[column] or 0).quantize(CENT)
            if amount == 0:
                continue
            credit_role = cr_role or NET_ASSETS[a["restriction"]]  # an opening balance goes to the fund's net assets
            dr, cr = (dr_role, credit_role) if amount > 0 else (credit_role, dr_role)
            tags = line_tags(conn, a["fund_id"], val["pool_id"]) + ([act["campfire_tag_id"]] if act["campfire_tag_id"] else [])
            for role, debit, credit in ((dr, abs(amount), Decimal(0)), (cr, Decimal(0), abs(amount))):
                acct = accounts[role]
                e.lines.append(Line(a["fund_id"], a["fund"], role, acct["number"] or "", acct["name"] or "",
                                    debit, credit, tags, pool=val["pool"]))
        if not e.lines:
            continue
        if p := posted.get(process):
            e.status, e.campfire_je_id, e.error = p["status"], p["campfire_je_id"], p["error"]
        entries.append(e)
    return entries


def demo_gifts(conn, val: dict, accounts: dict, act: dict) -> list[Entry]:
    """One entry per demo gift that came into the pool in this month, straight into investments."""
    from .staff import rows

    out = []
    for g in rows(conn, """
        SELECT s.gift_id, s.fund_id, s.entered_on, s.amount, g.receipt_number, d.name AS donor, d.campfire_customer_id,
               f.number || ' ' || f.name AS fund, coalesce(g.restriction, f.restriction) AS restriction
        FROM gift_slice s JOIN gift g ON g.id = s.gift_id JOIN donor d ON d.id = s.donor_id JOIN fund f ON f.id = s.fund_id
        WHERE g.demo AND s.pool_id = %s AND s.entered_on BETWEEN %s AND %s ORDER BY s.entered_on, s.gift_id
    """, (val["pool_id"], val["period_start"], val["period_end"])):
        amount = Decimal(g["amount"]).quantize(CENT)
        tags = line_tags(conn, g["fund_id"], val["pool_id"], restriction=g["restriction"])
        tags += [act["campfire_tag_id"]] if act["campfire_tag_id"] else []
        e = Entry(f"gift-{g['gift_id']}", act["name"], act["campfire_tag_id"], g["entered_on"],
                  f'Demo: gift from {g["donor"]}, receipt {g["receipt_number"]} ({g["fund"]})', f"gift-{g['gift_id']}",
                  donor=g["donor"], customer_id=g["campfire_customer_id"])
        for role, debit, credit in (("investments", amount, Decimal(0)), ("contributions", Decimal(0), amount)):
            acct = accounts[role]
            e.lines.append(Line(g["fund_id"], g["fund"], role, acct["number"] or "", acct["name"] or "",
                                debit, credit, tags, g["restriction"], val["pool"]))
        out.append(e)
    return out


def resolve_accounts(campfire_accounts: list[dict], entries: list[Entry]) -> dict[tuple[str, str], int]:
    """(role, number) -> Campfire account id, by number, or by subtype for unnumbered gain/loss accounts."""
    by_number = {str(a["number"]): a for a in campfire_accounts if a.get("number")}
    out, missing = {}, []
    for e in entries:
        for l in e.lines:
            key = (l.role, l.account_number)
            if key in out:
                continue
            hit = by_number.get(l.account_number) if l.account_number else None
            if hit is None and not l.account_number and l.role in SUBTYPE_FOR_ROLE:
                hits = [a for a in campfire_accounts if a.get("account_subtype") == SUBTYPE_FOR_ROLE[l.role]
                        and a.get("status", "ACTIVE") == "ACTIVE"]
                hit = hits[0] if len(hits) == 1 else None
            if hit is None:
                missing.append(f"{l.account_number or '(no number)'} {l.account_name}".strip())
            else:
                out[key] = int(hit["id"])
    if missing:
        raise JournalError("These accounts aren't in Campfire yet: " + "; ".join(sorted(set(missing)))
                           + ". Use Create in Campfire on Account setup, then post again.")
    return out


def ref_number(valuation_id: int, process: str) -> str:
    return f"LV{valuation_id}-{process}"[:100]


def payload(e: Entry, entity_id: int, ids: dict[tuple[str, str], int], valuation_id: int) -> dict:
    lines = []
    for n, l in enumerate(e.lines, 1):
        line = {
            "account": ids[(l.role, l.account_number)],
            "bank_description": f"{l.fund} · {e.name}",
            "external_id": f"lantern-v{valuation_id}-{e.process}-{n}",
            "tags": [{"id": t} for t in l.tags],
        }
        if e.customer_id:
            line["vendor"] = e.customer_id
        if l.debit:
            line["debit_amount_native"] = str(l.debit)
        else:
            line["credit_amount_native"] = str(l.credit)
        lines.append(line)
    body = {
        "type": "journal_entry",
        "date": e.date.isoformat(),
        "currency": "USD",
        "entity": entity_id,
        "memo": e.memo,
        "ref_number": ref_number(valuation_id, e.process),
        "custom_field_endowment_process": e.name,
        "custom_field_endowment_execution_id": e.execution_id,
        "transactions": lines,
    }
    if e.process == OPENING:  # the field is a list in Campfire, with no option for an opening balance
        del body["custom_field_endowment_process"]
    return body


def post(conn, client: CampfireClient, valuation_id: int, campfire_accounts: list[dict], entity_id: int) -> list[Entry]:
    """Post every type not posted yet. Returns the entries with their new status."""
    entries = build_entries(conn, valuation_id)
    todo = [e for e in entries if e.status is None]
    if not todo:
        return entries
    ids = resolve_accounts(campfire_accounts, todo)
    for e in todo:
        post_one(conn, client, e, valuation_id, ids, entity_id)
    return entries


def post_one(conn, client: CampfireClient, e: Entry, valuation_id: int, ids: dict, entity_id: int) -> None:
    """Claim one entry and send it. e carries the outcome: posted, failed (not created), or posting (no answer)."""
    claimed = conn.execute(
        "INSERT INTO valuation_journal (valuation_id, process) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (valuation_id, e.process),
    ).rowcount
    if claimed != 1:
        e.status = "posting"
        return
    conn.commit()  # keep the claim even if this request dies, so a second click can't post it again
    try:
        resp = client.post(JE_PATH, json=payload(e, entity_id, ids, valuation_id))
    except httpx.ConnectError:  # nothing was sent
        conn.execute("DELETE FROM valuation_journal WHERE valuation_id = %s AND process = %s", (valuation_id, e.process))
        e.status, e.error = "failed", "Lantern couldn't reach Campfire, so this wasn't posted. Try again."
        return
    except httpx.TransportError:
        e.status, e.error = "posting", "Campfire didn't answer, so the entry may or may not be there."
        return
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE valuation_journal SET status = 'posted', campfire_je_id = %s, posted_at = now() "
                     "WHERE valuation_id = %s AND process = %s", (e.campfire_je_id, valuation_id, e.process))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        # A refused entry was not created, so it can be tried again.
        conn.execute("DELETE FROM valuation_journal WHERE valuation_id = %s AND process = %s",
                     (valuation_id, e.process))
    conn.commit()
