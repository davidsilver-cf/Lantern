"""The Campfire journal for a donation: one entry per donation, posted with a button.

A donation is the gift rows entered together (one per fund, sharing donation_id).
Dave's rules (2026-12-20): one journal per gift, however many funds it covers;
the money sits in a suspense account until it is moved into a pool by a separate
entry; posting is a button; pledge payments are collected through the pledge's
Campfire invoices, so Lantern never posts them.

    cash, check, wire   Dr Gifts awaiting investment (suspense)   Cr Contributions
    stock               Dr Investments in pools                    Cr Contributions

When the money is invested, a second entry (the transfer, also on a button) moves it:

    invested            Dr Investments in pools (per pool slice)  Cr Gifts awaiting investment (per fund)

A pledge payment has no journal here (Campfire's invoice booked it), but it has this second
entry, from cash instead of suspense: see app/pledge_payments.py.

The transfer only moves money between balance sheet accounts. Lantern's fund and donor
totals count the gift from its gift date; its pools count it from the invested date, so cash
that isn't in a pool's valuation yet can't show up there as a loss (gift_slice in schema.sql).

The debit is one line per fund (a stock gift: one per pool slice, since the shares
are already an investment). The credit is one line per pool slice of each fund, so
contribution revenue carries its pool tag. Every line carries the donor's Campfire
customer (the line's vendor), the fund, restriction and Contribution activity tags. The
restriction is the gift's own (app/restrictions.py), which can differ from the fund's.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx

from . import pledge_payments
from .campfire import CampfireClient
from .journals import CENT, JE_PATH, Entry, JournalError, Line, resolve_accounts
from .posting import line_tags

PROCESS = "contribution"


class NotPostable(JournalError):
    """The donation can't be posted as it stands (pledge payment, sample data, no customer)."""


def donation_rows(conn, donation_id: int) -> list[dict]:
    from .staff import rows  # staff imports this module

    found = rows(conn, """
        SELECT g.*, d.name AS donor, d.campfire_customer_id, f.number || ' ' || f.name AS fund,
               f.restriction AS fund_restriction,
               -- the class Campfire has the gift in now, or NULL if it isn't posted
               coalesce((SELECT r.to_restriction FROM gift_reclass r WHERE r.gift_id = g.id AND r.status = 'posted'
                         ORDER BY r.id DESC LIMIT 1), g.posted_restriction) AS booked
        FROM gift g JOIN donor d ON d.id = g.donor_id JOIN fund f ON f.id = g.fund_id
        WHERE coalesce(g.donation_id, g.id) = %s ORDER BY g.id
    """, (donation_id,))
    for g in found:
        g["restriction"] = g["restriction"] or g["fund_restriction"]
    return found


def blocker(gifts: list[dict], transfer: bool = False) -> str | None:
    """Why this donation (or its move into investments) can't post, or None."""
    if not gifts:
        return "No such gift."
    lead = gifts[0]
    if lead["demo"]:
        return "Sample gifts never post to Campfire."
    if not transfer and any(g["pledge_id"] for g in gifts):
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

    def add(g, role, debit, credit, tags, pool=None):
        acct = roles[role]
        e.lines.append(Line(g["fund_id"], g["fund"], role, acct["number"] or "", acct["name"] or "",
                            debit, credit, tags, cls(g), pool))

    def cls(g):  # once posted, the class it was posted with
        return g["posted_restriction"] or g["restriction"]

    for g in gifts:
        slices = rows(conn, """SELECT gp.pool_id, gp.amount, p.name AS pool FROM gift_pool gp JOIN pool p ON p.id = gp.pool_id
                               WHERE gp.gift_id = %s ORDER BY gp.amount DESC, gp.pool_id""",
                      (g["id"],)) or [{"pool_id": None, "amount": g["amount"], "pool": None}]
        amount = Decimal(g["amount"]).quantize(CENT)
        if g["method"] == "stock":
            for s in slices:
                add(g, "investments", Decimal(s["amount"]).quantize(CENT), Decimal(0),
                    line_tags(conn, g["fund_id"], s["pool_id"], restriction=cls(g)) + act_tags, s["pool"])
        else:
            add(g, "suspense", amount, Decimal(0), line_tags(conn, g["fund_id"], with_pool=False, restriction=cls(g)) + act_tags)
        for s in slices:
            add(g, "contributions", Decimal(0), Decimal(s["amount"]).quantize(CENT),
                line_tags(conn, g["fund_id"], s["pool_id"], restriction=cls(g)) + act_tags, s["pool"])

    posted = rows(conn, "SELECT * FROM gift_journal WHERE donation_id = %s", (donation_id,))
    if posted:
        e.status, e.campfire_je_id, e.error = posted[0]["status"], posted[0]["campfire_je_id"], posted[0]["error"]
    return e


def payload(e: Entry, entity_id: int, ids: dict[tuple[str, str], int], donation_id: int, customer_id: int,
            tag: str = "g") -> dict:
    """tag tells the gift journal (g) from the investment transfer (gi) in external ids and the reference."""
    lines = []
    for n, l in enumerate(e.lines, 1):
        line = {
            "account": ids[(l.role, l.account_number)],
            "vendor": customer_id,
            "bank_description": f"{l.fund} · {e.name}",
            "external_id": f"lantern-{tag}{donation_id}-{n}",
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
        "ref_number": f"L{tag.upper()}{donation_id}",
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
        for g in gifts:
            conn.execute("UPDATE gift SET posted_restriction = %s WHERE id = %s", (g["restriction"], g["id"]))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        # A refused entry was not created, so it can be tried again.
        conn.execute("DELETE FROM gift_journal WHERE donation_id = %s", (donation_id,))
    return e


# ---------- moving the money from suspense into the pools ----------

def transfer_blocker(conn, gifts: list[dict], gift_entry: Entry) -> str | None:
    """Why the donation's investment transfer can't post, or None."""
    if why := blocker(gifts, transfer=True):
        return why
    if gifts[0]["method"] == "stock":
        return "Stock gifts go straight to Investments, so there is nothing to move."
    if gifts[0]["pledge_id"]:
        return pledge_payments.invest_blocker(conn, gifts)
    if gift_entry.status != "posted":
        return "Post the gift's journal first."
    return None


def date_blocker(conn, donation_id: int, gift_date: date, invested_on: date) -> str | None:
    """Why the money can't be invested on that day, or None."""
    if invested_on < gift_date:
        return "The investment date can't be before the gift date."
    if valued := pledge_payments.valued_pools(conn, donation_id, invested_on):
        return ("; ".join(f"{p['name']} is already valued through {p['period_end']}" for p in valued)
                + ". That valuation left this money out, so use a later date, or delete the valuation, "
                  "post this, and enter it again.")
    return None


def build_transfer(conn, donation_id: int, invested_on: date | None = None) -> Entry:
    from .staff import pool_accounts, rows

    gifts = donation_rows(conn, donation_id)
    if not gifts:
        raise JournalError(f"No gift {donation_id}")
    lead = gifts[0]
    done = rows(conn, "SELECT * FROM gift_transfer WHERE donation_id = %s", (donation_id,))
    when = done[0]["invested_on"] if done else (invested_on or date.today())
    roles = {r["role"]: r for r in rows(conn, "SELECT * FROM account_role")}
    act = rows(conn, "SELECT * FROM activity_tag WHERE process = %s", (PROCESS,))
    act = act[0] if act else {"name": "Contribution", "campfire_tag_id": None}
    act_tags = [act["campfire_tag_id"]] if act["campfire_tag_id"] else []
    e = Entry(PROCESS, act["name"], act["campfire_tag_id"], when,
              f'Invest {"pledge payment" if lead["pledge_id"] else "gift"} from {lead["donor"]}, receipt {lead["receipt_number"]}', f"gift-{donation_id}-invest")

    def add(g, role, debit, credit, tags, slice_=None):
        acct = roles[role]
        if slice_ and slice_["pool_id"]:  # a pool can have its own investments account, which its valuations use
            acct = next(a for a in pool_accounts(conn, slice_["pool_id"]) if a["role"] == role)
        e.lines.append(Line(g["fund_id"], g["fund"], role, acct["number"] or "", acct["name"] or "",
                            debit, credit, tags, pool=slice_["pool"] if slice_ else None))

    zero, total = Decimal(0), sum((Decimal(g["amount"]).quantize(CENT) for g in gifts), Decimal(0))
    no_fund = {"fund_id": None, "fund": "No fund"}  # as Campfire booked the payment
    for g in gifts:
        slices = rows(conn, """SELECT gp.pool_id, gp.amount, p.name AS pool FROM gift_pool gp JOIN pool p ON p.id = gp.pool_id
                               WHERE gp.gift_id = %s ORDER BY gp.amount DESC, gp.pool_id""",
                      (g["id"],)) or [{"pool_id": None, "amount": g["amount"], "pool": None}]
        for s in slices:
            if amount := Decimal(s["amount"]).quantize(CENT):
                add(g, "investments", amount, zero, line_tags(
                    conn, g["fund_id"], s["pool_id"], restriction=g["booked"] or g["restriction"]) + act_tags, s)
    if lead["pledge_id"]:
        add(no_fund, "cash", zero, total, [])
        add(no_fund, "pledge_receipts", total, zero, [])
    for g in gifts:
        if lead["pledge_id"]:
            add(g, "pledge_receipts", zero, Decimal(g["amount"]).quantize(CENT), line_tags(
                conn, g["fund_id"], with_pool=False, restriction=pledge_payments.receivable_class(g)) + act_tags)
            continue
        add(g, "suspense", Decimal(0), Decimal(g["amount"]).quantize(CENT),
            line_tags(conn, g["fund_id"], with_pool=False, restriction=g["booked"] or g["restriction"]) + act_tags)
    if done:
        e.status, e.campfire_je_id, e.error = done[0]["status"], done[0]["campfire_je_id"], done[0]["error"]
    return e


def post_transfer(conn, client: CampfireClient, donation_id: int, campfire_accounts: list[dict], entity_id: int,
                  invested_on: date) -> Entry:
    """Post the entry that moves the donation from suspense into its pools, once."""
    gifts = donation_rows(conn, donation_id)
    if why := transfer_blocker(conn, gifts, build_entry(conn, donation_id)):
        raise NotPostable(why)
    e = build_transfer(conn, donation_id, invested_on)
    if e.status is not None:
        return e
    if why := date_blocker(conn, donation_id, gifts[0]["gift_date"], invested_on):
        raise NotPostable(why)
    if conn.execute("SELECT 1 FROM gift_reclass WHERE status = 'posting' AND gift_id = ANY(%s)",
                    ([g["id"] for g in gifts],)).fetchone():
        raise NotPostable("A restriction change on this gift is still posting; check Campfire first.")
    ids = resolve_accounts(campfire_accounts, [e])
    claimed = conn.execute("INSERT INTO gift_transfer (donation_id, invested_on) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                           (donation_id, invested_on)).rowcount
    if claimed != 1:
        e.status = "posting"
        return e
    conn.commit()  # keep the claim even if this request dies, so a second click can't post it again
    try:
        resp = client.post(JE_PATH, json=payload(e, entity_id, ids, donation_id, int(gifts[0]["campfire_customer_id"]), "gi"))
    except httpx.ConnectError:  # nothing was sent
        conn.execute("DELETE FROM gift_transfer WHERE donation_id = %s", (donation_id,))
        raise JournalError("Lantern couldn't reach Campfire, so nothing was posted. Try again.") from None
    except httpx.TransportError:
        raise JournalError("Campfire didn't answer, so the entry may or may not be there. "
                           "Check Campfire before trying again.") from None
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE gift_transfer SET status = 'posted', campfire_je_id = %s, posted_at = now() "
                     "WHERE donation_id = %s", (e.campfire_je_id, donation_id))
        if gifts[0]["pledge_id"]:  # its only entry from Lantern, so this is what makes it Posted in the lists
            conn.execute("UPDATE gift SET campfire_je_id = %s WHERE coalesce(donation_id, id) = %s",
                         (e.campfire_je_id, donation_id))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        conn.execute("DELETE FROM gift_transfer WHERE donation_id = %s", (donation_id,))
    return e


def retry_transfer(conn, donation_id: int) -> None:
    """Staff looked and the unanswered entry isn't in Campfire: let it be posted again."""
    conn.execute("DELETE FROM gift_transfer WHERE donation_id = %s AND status = 'posting'", (donation_id,))
