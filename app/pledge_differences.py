"""Where a pledge's Campfire invoices disagree with the pledge in Lantern.

Dave (2027-01-01): flag it when an invoice is different from its pledge. The contract is often set
up by hand in Campfire, and its tags carry to every invoice and revenue entry, while Lantern tags
the money it moves into the pools from the pledge. If they differ, reports by fund or restriction
are wrong even though every account adds up.

Compared: each invoice line's fund and restriction tags, each fund's share, and the invoice's date
and amount against the billing schedule. So is a payment already moved into the pools, in case the
pledge's restriction was changed afterward. Campfire's connection doesn't show the contract's own
tags, so a mistake there shows up with its first invoice. Nothing here stops a posting.
"""

from __future__ import annotations

from decimal import Decimal

from . import pledge_invoices, pledge_payments, pledge_split
from .pledge_journals import pledge_restriction
from .restrictions import LABELS


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def find(conn, pledge_id: int) -> list[dict]:
    """[{invoice_ids, invoice, kind, text}], oldest invoice first. kind: tags, split, schedule or
    payment (already in the pools under another restriction; invoice is then the receipt number)."""
    ids = pledge_payments.contract_ids(conn, pledge_id)
    invoices = pledge_invoices.for_contract(conn, ids)["invoices"] if ids else []
    if not invoices:
        return []
    split = {f["fund_id"]: f for f in pledge_split.funds(conn, pledge_id)}
    funds = {r["tag"]: r for r in _rows(conn, "SELECT campfire_tag_id AS tag, id, number || ' ' || name AS name FROM fund "
                                              "WHERE campfire_tag_id IS NOT NULL")}
    classes = {r["tag"]: r["restriction"] for r in _rows(
        conn, "SELECT campfire_tag_id AS tag, restriction FROM restriction_tag WHERE campfire_tag_id IS NOT NULL")}
    tagged = set(classes.values())
    out: list[dict] = []

    def add(found: list[dict], kind: str, text: str):
        out.append({"invoice_ids": [i["id"] for i in found], "kind": kind, "text": text,
                    "invoice": ", ".join(i["invoice_number"] or f"Invoice {i['id']}" for i in found)})

    days: dict = {}  # a pledge with a contract per fund gets one invoice from each on the same day
    for i in invoices:
        days.setdefault(i["invoice_date"], []).append(i)
    for found in days.values():
        if any(i["lines"] is None for i in found):
            continue
        by_fund: dict[int, Decimal] = {}
        complete = True
        for i in found:
            seen = set()
            for l in i["lines"]:
                amount = Decimal(l["amount"])
                if not amount:
                    continue
                fund = next((funds[t] for t in l["tags"] if t in funds), None)
                has = next((classes[t] for t in l["tags"] if t in classes), None)
                if fund is None:
                    complete = False
                    add([i], "tags", f"A ${amount:,.2f} line has no fund tag in Campfire.")
                    continue
                by_fund[fund["id"]] = by_fund.get(fund["id"], Decimal(0)) + amount
                if fund["id"] not in split:
                    complete = False
                    add([i], "tags", f"{fund['name']} is on the invoice but not on the pledge.")
                    continue
                want = pledge_restriction(split[fund["id"]]["restriction"])
                if has != want and want in tagged and (fund["id"], has) not in seen:
                    seen.add((fund["id"], has))
                    add([i], "tags", f"{fund['name']} is tagged {LABELS[has].lower()} in Campfire" if has else
                        f"{fund['name']} has no restriction tag in Campfire")
                    out[-1]["text"] += f", but the pledge says {LABELS[want].lower()}."
        if complete:
            total = sum(by_fund.values(), Decimal(0))
            for x in pledge_split.payment_lines(conn, pledge_id, total):
                want, has = Decimal(x["amount"]), by_fund.get(x["fund_id"], Decimal(0))
                if want != has:
                    add(found, "split", f"{split[x['fund_id']]['fund']} is ${has:,.2f} in Campfire, "
                                        f"but the pledge's split makes it ${want:,.2f}.")
    sched = _rows(conn, "SELECT seq, due_date, amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq", (pledge_id,))
    for i in pledge_invoices.match_schedule(sched, invoices)[1]:
        add([i], "schedule", f"No payment on the pledge's schedule is dated {i['invoice_date']} for ${i['total_amount']:,.2f}.")
    for g in _rows(conn, """
            SELECT g.fund_id, g.receipt_number, coalesce(g.restriction, f.restriction) AS has, p.invoice_id
            FROM gift g JOIN fund f ON f.id = g.fund_id
            JOIN gift_transfer t ON t.donation_id = coalesce(g.donation_id, g.id)
            JOIN pledge_receipt r ON r.donation_id = t.donation_id JOIN campfire_invoice_payment p ON p.id = r.campfire_payment_id
            WHERE g.pledge_id = %s ORDER BY g.gift_date, g.id""", (pledge_id,)):
        want = split[g["fund_id"]]["restriction"] if g["fund_id"] in split else g["has"]
        if g["has"] != want:  # the pledge was changed after this payment went into the pools
            out.append({"invoice_ids": [g["invoice_id"]], "invoice": g["receipt_number"], "kind": "payment",
                        "text": f"{split[g['fund_id']]['fund']} went into the pools as {LABELS[g['has']].lower()}, "
                                f"but the pledge now says {LABELS[want].lower()}."})
    return out


def unread(conn, pledge_id: int) -> bool:
    """True when Campfire sent an invoice without its lines, so its tags couldn't be compared."""
    ids = pledge_payments.contract_ids(conn, pledge_id)
    return bool(ids) and any(i["lines"] is None for i in pledge_invoices.for_contract(conn, ids)["invoices"])


def for_payment(conn, donation_id: int) -> list[dict]:
    """The differences on the invoice a recorded pledge payment paid."""
    p = pledge_payments.campfire_payment(conn, donation_id)
    if p is None or p["id"] is None:
        return []
    pledge_id = conn.execute("SELECT pledge_id FROM gift WHERE id = %s", (donation_id,)).fetchone()[0]
    return [d for d in find(conn, pledge_id) if p["id"] in d["invoice_ids"]]
