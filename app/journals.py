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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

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
    accounts = {a["role"]: a for a in pool_accounts(conn, val["pool_id"])}
    activity = {r["process"]: r for r in rows(conn, "SELECT * FROM activity_tag")}
    posted = {r["process"]: r for r in rows(conn, "SELECT * FROM valuation_journal WHERE valuation_id = %s",
                                            (valuation_id,))}
    allocs = rows(conn, """
        SELECT a.*, f.number || ' ' || f.name AS fund FROM pool_allocation a JOIN fund f ON f.id = a.fund_id
        WHERE a.valuation_id = %s ORDER BY f.number
    """, (valuation_id,))
    entries = []
    for process, (column, dr_role, cr_role) in TYPES.items():
        act = activity.get(process, {"name": process, "campfire_tag_id": None})
        e = Entry(process, act["name"], act["campfire_tag_id"], val["period_end"],
                  f'{val["pool"]} {act["name"]} for the period ended {val["period_end"]}',
                  execution_id(valuation_id))
        for a in allocs:
            amount = Decimal(a[column] or 0).quantize(CENT)
            if amount == 0:
                continue
            dr, cr = (dr_role, cr_role) if amount > 0 else (cr_role, dr_role)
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


def payload(e: Entry, entity_id: int, ids: dict[tuple[str, str], int], valuation_id: int) -> dict:
    lines = []
    for n, l in enumerate(e.lines, 1):
        line = {
            "account": ids[(l.role, l.account_number)],
            "bank_description": f"{l.fund} · {e.name}",
            "external_id": f"lantern-v{valuation_id}-{e.process}-{n}",
            "tags": [{"id": t} for t in l.tags],
        }
        if l.debit:
            line["debit_amount_native"] = str(l.debit)
        else:
            line["credit_amount_native"] = str(l.credit)
        lines.append(line)
    return {
        "type": "journal_entry",
        "date": e.date.isoformat(),
        "currency": "USD",
        "entity": entity_id,
        "memo": e.memo,
        "ref_number": f"LV{valuation_id}-{e.process}"[:100],
        "custom_field_endowment_process": e.name,
        "custom_field_endowment_execution_id": e.execution_id,
        "transactions": lines,
    }


def post(conn, client: CampfireClient, valuation_id: int, campfire_accounts: list[dict], entity_id: int) -> list[Entry]:
    """Post every type not posted yet. Returns the entries with their new status."""
    entries = build_entries(conn, valuation_id)
    todo = [e for e in entries if e.status is None]
    if not todo:
        return entries
    ids = resolve_accounts(campfire_accounts, todo)
    for e in todo:
        claimed = conn.execute(
            "INSERT INTO valuation_journal (valuation_id, process) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (valuation_id, e.process),
        ).rowcount
        if claimed != 1:
            e.status = "posting"
            continue
        resp = client.post(JE_PATH, json=payload(e, entity_id, ids, valuation_id))
        if resp.status_code in (200, 201):
            e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
            conn.execute("UPDATE valuation_journal SET status = 'posted', campfire_je_id = %s, posted_at = now() "
                         "WHERE valuation_id = %s AND process = %s", (e.campfire_je_id, valuation_id, e.process))
        else:
            e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
            # A refused entry was not created, so it can be tried again.
            conn.execute("DELETE FROM valuation_journal WHERE valuation_id = %s AND process = %s",
                         (valuation_id, e.process))
    return entries
