"""The Campfire journal for a donation: one entry per donation, posted with a button.

A donation is the gift rows entered together (one per fund, sharing donation_id).
Dave's rules (2026-12-20): one journal per gift, however many funds it covers;
the money sits in a suspense account until it is moved into a pool by a separate
entry; posting is a button; pledge payments are collected through the pledge's
Campfire invoices, so Lantern never posts them.

    cash, check, wire   Dr Gifts awaiting investment (suspense)   Cr Contributions
    stock               Dr Investments in pools                    Cr Contributions

The debit is one line per fund (a stock gift: one per pool slice, since the shares
are already an investment). The credit is one line per pool slice of each fund, so
contribution revenue carries its pool tag. Every line carries the donor's Campfire
customer (the line's vendor), the fund, restriction and Contribution activity tags.
"""

from __future__ import annotations

from decimal import Decimal

from .campfire import CampfireClient
from .journals import CENT, JE_PATH, Entry, JournalError, Line, resolve_accounts
from .posting import line_tags

PROCESS = "contribution"


class NotPostable(JournalError):
    """The donation can't be posted as it stands (pledge payment, sample data, no customer)."""


def donation_rows(conn, donation_id: int) -> list[dict]:
    from .staff import rows  # staff imports this module

    return rows(conn, """
        SELECT g.*, d.name AS donor, d.campfire_customer_id, f.number || ' ' || f.name AS fund
        FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
        WHERE coalesce(g.donation_id, g.id) = %s ORDER BY g.id
    """, (donation_id,))


def blocker(gifts: list[dict]) -> str | None:
    """Why this donation can't post, or None."""
    if not gifts:
        return "No such gift."
    lead = gifts[0]
    if lead["demo"]:
        return "Sample gifts never post to Campfire."
    if any(g["pledge_id"] for g in gifts):
        return "Pledge payments are collected through the pledge's Campfire invoices, so Lantern doesn't post them."
    if not lead["campfire_customer_id"]:
        return "Link the donor to a Campfire customer first, on the donor's page."
    return None


def build_entry(conn, donation_id: int) -> Entry:
    from .staff import rows

    gifts = donation_rows(conn, donation_id)
    if not gifts:
        raise JournalError(f"No gift {donation_id}")
    lead = gifts[0]
    roles = {r["role"]: r for r in rows(conn, "SELECT * FROM account_role")}
    act = rows(conn, "SELECT * FROM activity_tag WHERE process = %s", (PROCESS,))
    act = act[0] if act else {"name": "Contribution", "campfire_tag_id": None}
    act_tags = [act["campfire_tag_id"]] if act["campfire_tag_id"] else []
    funds = ", ".join(g["fund"] for g in gifts)
    e = Entry(PROCESS, act["name"], act["campfire_tag_id"], lead["gift_date"],
              f'Gift from {lead["donor"]}, receipt {lead["receipt_number"]} ({funds})',
              f"gift-{donation_id}")

    def add(g, role, debit, credit, tags):
        acct = roles[role]
        e.lines.append(Line(g["fund_id"], g["fund"], role, acct["number"] or "", acct["name"] or "",
                            debit, credit, tags))

    for g in gifts:
        slices = rows(conn, "SELECT pool_id, amount FROM gift_pool WHERE gift_id = %s ORDER BY amount DESC, pool_id",
                      (g["id"],)) or [{"pool_id": None, "amount": g["amount"]}]
        amount = Decimal(g["amount"]).quantize(CENT)
        if g["method"] == "stock":
            for s in slices:
                add(g, "investments", Decimal(s["amount"]).quantize(CENT), Decimal(0),
                    line_tags(conn, g["fund_id"], s["pool_id"]) + act_tags)
        else:
            add(g, "suspense", amount, Decimal(0), line_tags(conn, g["fund_id"], with_pool=False) + act_tags)
        for s in slices:
            add(g, "contributions", Decimal(0), Decimal(s["amount"]).quantize(CENT),
                line_tags(conn, g["fund_id"], s["pool_id"]) + act_tags)

    posted = rows(conn, "SELECT * FROM gift_journal WHERE donation_id = %s", (donation_id,))
    if posted:
        e.status, e.campfire_je_id, e.error = posted[0]["status"], posted[0]["campfire_je_id"], posted[0]["error"]
    return e


def payload(e: Entry, entity_id: int, ids: dict[tuple[str, str], int], donation_id: int, customer_id: int) -> dict:
    lines = []
    for n, l in enumerate(e.lines, 1):
        line = {
            "account": ids[(l.role, l.account_number)],
            "vendor": customer_id,
            "bank_description": f"{l.fund} · {e.name}",
            "external_id": f"lantern-g{donation_id}-{n}",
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
        "ref_number": f"LG{donation_id}",
        "custom_field_endowment_process": e.name,
        "custom_field_endowment_execution_id": e.execution_id,
        "transactions": lines,
    }


def post(conn, client: CampfireClient, donation_id: int, campfire_accounts: list[dict], entity_id: int) -> Entry:
    """Post the donation's journal unless it's posted or being posted. Returns it with its status."""
    gifts = donation_rows(conn, donation_id)
    if why := blocker(gifts):
        raise NotPostable(why)
    e = build_entry(conn, donation_id)
    if e.status is not None:
        return e
    ids = resolve_accounts(campfire_accounts, [e])
    claimed = conn.execute("INSERT INTO gift_journal (donation_id) VALUES (%s) ON CONFLICT DO NOTHING",
                           (donation_id,)).rowcount
    if claimed != 1:
        e.status = "posting"
        return e
    resp = client.post(JE_PATH, json=payload(e, entity_id, ids, donation_id, int(gifts[0]["campfire_customer_id"])))
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE gift_journal SET status = 'posted', campfire_je_id = %s, posted_at = now() "
                     "WHERE donation_id = %s", (e.campfire_je_id, donation_id))
        conn.execute("UPDATE gift SET campfire_je_id = %s WHERE coalesce(donation_id, id) = %s", (e.campfire_je_id, donation_id))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        # A refused entry was not created, so it can be tried again.
        conn.execute("DELETE FROM gift_journal WHERE donation_id = %s", (donation_id,))
    return e
