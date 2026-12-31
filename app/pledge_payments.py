"""Pledge payments: from a paid Campfire invoice to the pledge's funds and their pools.

Dave (2026-12-31): once a pledge payment is received, how is it allocated across funds and
then into the pools? Campfire collects the payment on the invoice; Lantern then

1. records it on the pledge, split by the pledge's funds and pool mix (record), and
2. posts the entry that puts the cash to work (gift_journals.post_transfer), on a button.

A Campfire payment is tied to one recorded payment (pledge_receipt), so it can't be recorded
twice. One typed in by hand is matched to its Campfire payment instead of recorded again. Only
a tied payment can be invested in Campfire: that is how Lantern knows the cash is there.

Campfire's own payment entry carries no fund:

    invoice paid    Dr Cash  (no tags)                        Cr Accounts receivable  (no tags)

though the invoice's receivable was tagged by fund, and Campfire doesn't let journals touch
Accounts receivable. So the entry credits the cash without a fund too, or each fund would
show negative cash. A pair of lines in Pledge receipts by fund then gives the payment to its
funds, so every fund still balances. That account always totals zero; for each fund it offsets
the paid receivable Campfire still shows under the fund's tag.

    invested        Dr Investments in pools   (fund, pool)    Cr Cash  (no tags)
                    Dr Pledge receipts by fund  (no tags)     Cr Pledge receipts by fund  (fund)

It never credits contributions: the contract or the pledge's journal books the revenue.
"""

from __future__ import annotations

from decimal import Decimal

from . import allocations, pledge_invoices, pledge_split

CREDIT_MEMO = "CREDIT_MEMO"  # settles an invoice without any cash


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def contract_ids(conn, pledge_id: int) -> list[int]:
    """The Campfire contract(s) that bill the pledge."""
    return [r["id"] for r in _rows(conn, """
        SELECT DISTINCT id FROM (
            SELECT campfire_contract_id AS id FROM pledge_contract WHERE pledge_id = %(p)s
            UNION SELECT campfire_contract_id FROM pledge WHERE id = %(p)s) c
        WHERE id IS NOT NULL ORDER BY id""", {"p": pledge_id})]


def recorded(conn, pledge_id: int) -> list[dict]:
    """The pledge's payments, one row each however many funds they cover: funds, whether each is tied to a
    Campfire payment, and its entry into the pools."""
    found = _rows(conn, """
        SELECT coalesce(g.donation_id, g.id) AS id, min(g.gift_date) AS gift_date, min(g.receipt_number) AS receipt_number,
               sum(g.amount) AS amount, min(g.method) AS method, r.campfire_payment_id,
               t.status AS transfer_status, t.invested_on, t.campfire_je_id
        FROM gift g LEFT JOIN pledge_receipt r ON r.donation_id = coalesce(g.donation_id, g.id)
        LEFT JOIN gift_transfer t ON t.donation_id = coalesce(g.donation_id, g.id)
        WHERE g.pledge_id = %s GROUP BY coalesce(g.donation_id, g.id), r.campfire_payment_id, t.donation_id
        ORDER BY min(g.gift_date), 1
    """, (pledge_id,))
    for p in found:
        p["funds"] = _rows(conn, """SELECT f.number || ' ' || f.name AS fund, g.amount FROM gift g JOIN fund f ON f.id = g.fund_id
                                    WHERE coalesce(g.donation_id, g.id) = %s ORDER BY g.id""", (p["id"],))
    return found


def received(conn, pledge_id: int) -> list[dict]:
    """The live cash payments on the pledge's Campfire invoices. Each has "donation_id" and
    "receipt_number" once recorded, or "matches": hand-typed payments of the same amount."""
    ids = contract_ids(conn, pledge_id)
    if not ids:
        return []
    taken = {r["campfire_payment_id"]: r for r in _rows(conn, """
        SELECT r.campfire_payment_id, r.donation_id, g.receipt_number
        FROM pledge_receipt r JOIN gift g ON g.id = r.donation_id""")}
    loose = [p for p in recorded(conn, pledge_id) if not p["campfire_payment_id"] and p["method"] != "stock"]
    out = []
    for p in pledge_invoices.for_contract(conn, ids)["payments"]:
        if p["payment_type"] == CREDIT_MEMO or p["amount"] <= 0:
            continue
        hit = taken.get(p["id"], {})
        out.append({**p, "donation_id": hit.get("donation_id"), "receipt_number": hit.get("receipt_number"),
                    "matches": [] if hit else [x for x in loose if x["amount"] == p["amount"]]})
    return out


def _claimable(conn, pledge_id: int, payment_id: int) -> dict:
    """The Campfire payment, if it can still be recorded on this pledge. Holds the pledge until commit."""
    conn.execute("SELECT 1 FROM pledge WHERE id = %s FOR UPDATE", (pledge_id,))
    p = next((x for x in received(conn, pledge_id) if x["id"] == payment_id), None)
    if p is None:
        raise ValueError("That payment isn't on this pledge's Campfire invoices any more. Read from Campfire again.")
    if p["donation_id"]:
        raise ValueError(f"That payment is already recorded, as receipt {p['receipt_number']}.")
    return p


def record(conn, pledge_id: int, payment_id: int, another: bool = False) -> int:
    """Record a Campfire payment on the pledge, split the pledge's way. Returns the donation id.
    another: staff said it isn't one of the hand-typed payments of the same amount."""
    from .staff import save_donation

    p = _claimable(conn, pledge_id, payment_id)
    if p["matches"] and not another:
        raise ValueError(f"A payment of {p['amount']:,.2f} is already recorded by hand, as receipt "
                         f"{p['matches'][0]['receipt_number']}. Match them, or say it's a different payment.")
    pledge = _rows(conn, "SELECT donor_id, total_amount, restriction_note FROM pledge WHERE id = %s", (pledge_id,))[0]
    left = pledge["total_amount"] - sum((x["amount"] for x in recorded(conn, pledge_id)), Decimal(0))
    if p["amount"] > left:
        raise ValueError(f"The payment is {p['amount']:,.2f} but only {left:,.2f} is left on the pledge. "
                         "Check whether it's already recorded, or edit the pledge's amount.")
    split = pledge_split.funds(conn, pledge_id)
    lines = [(x["fund_id"], Decimal(x["amount"])) for x in pledge_split.payment_lines(conn, pledge_id, p["amount"])]
    lines = [(f, a) for f, a in lines if a]
    own, defaults = pledge_split.pool_mix(conn, pledge_id), allocations.all_mixes(conn)
    own = own if len(split) == 1 else {}
    for x in split:
        if not own and not defaults.get(x["fund_id"]):
            raise ValueError(f"{x['fund']} has no default pool mix yet. Set one on the fund first.")
    donation_id = save_donation(
        conn, donor_id=pledge["donor_id"], lines=lines, pledge_id=pledge_id, when=p["payment_date"],
        method="invoice", reference=p["invoice_number"], classes={x["fund_id"]: x["restriction"] for x in split},
        restriction_note=pledge["restriction_note"], mixes={f: own or defaults[f] for f, _ in lines}, custom=bool(own))
    _tie(conn, pledge_id, payment_id, donation_id)
    return donation_id


def match(conn, pledge_id: int, payment_id: int, donation_id: int) -> None:
    """Tie a payment typed in by hand to the Campfire payment it is."""
    p = _claimable(conn, pledge_id, payment_id)
    if donation_id not in [x["id"] for x in p["matches"]]:
        raise ValueError("Pick a payment on this pledge with the same amount that isn't matched yet.")
    _tie(conn, pledge_id, payment_id, donation_id)


def _tie(conn, pledge_id: int, payment_id: int, donation_id: int) -> None:
    if conn.execute("INSERT INTO pledge_receipt (campfire_payment_id, donation_id, pledge_id) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (payment_id, donation_id, pledge_id)).rowcount != 1:
        raise ValueError("That payment is already recorded.")


# ---------- investing it ----------

def campfire_payment(conn, donation_id: int) -> dict | None:
    """The Campfire payment behind a recorded one: its invoice, and whether it still stands."""
    found = _rows(conn, """
        SELECT r.campfire_payment_id, p.amount, p.payment_date, p.voided_date, p.invoice_id AS id, i.invoice_number,
               p.id IS NOT NULL AND p.voided_date IS NULL
                   AND lower(coalesce(i.status, '')) <> 'voided' AS live
        FROM pledge_receipt r LEFT JOIN campfire_invoice_payment p ON p.id = r.campfire_payment_id
        LEFT JOIN campfire_invoice i ON i.id = p.invoice_id WHERE r.donation_id = %s
    """, (donation_id,))
    return found[0] if found else None


def invest_blocker(conn, gifts: list[dict]) -> str | None:
    """Why a pledge payment's entry into the pools can't post, or None. gifts are donation_rows()."""
    lead = gifts[0]
    p = campfire_payment(conn, lead["donation_id"] or lead["id"])
    if p is None:
        return "Match this to its Campfire invoice payment first, on the pledge's page."
    if not p["live"]:
        return "Campfire no longer has this invoice payment, so there is no cash to invest."
    if p["amount"] != sum((g["amount"] for g in gifts), Decimal(0)):
        return f"The payment is now {p['amount']:,.2f} in Campfire, which isn't what's recorded here."
    return None


def receivable_class(gift: dict) -> str:
    """The restriction tag on the receivable this payment settles: temporary until paid for a
    pledge without donor restrictions (pledge_journals.pledge_restriction)."""
    from .pledge_journals import pledge_restriction

    return pledge_restriction(gift["restriction"])


def late_pools(conn, donation_id: int) -> list[dict]:
    """Pools this money goes into that are already valued past its date, so their numbers leave it out."""
    return _rows(conn, """
        SELECT DISTINCT p.id, p.name, last.period_end
        FROM gift g JOIN gift_pool gp ON gp.gift_id = g.id JOIN pool p ON p.id = gp.pool_id
        JOIN LATERAL (SELECT max(v.period_end) AS period_end, max(v.created_at) AS saved
                      FROM pool_valuation v WHERE v.pool_id = p.id AND v.period_end >= g.gift_date) last ON TRUE
        WHERE coalesce(g.donation_id, g.id) = %s AND last.period_end IS NOT NULL AND g.created_at > last.saved
        ORDER BY p.name""", (donation_id,))
