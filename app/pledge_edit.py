"""Change or delete a saved pledge.

Dave (2026-12-31): a pledge has to be editable, for example to match the contract set up by
hand in Campfire, and so does its link to that contract. Lantern never changes the contract
in Campfire; the page says so.

Fixed once the pledge's journal is in Campfire: that journal booked the amount, the discount
and the funds, and the monthly unwind follows from them. A pledge with payments recorded
against it can be edited (not below what's paid) but not deleted.
"""

from __future__ import annotations

from decimal import Decimal

from . import pledge_contracts, pledge_split, restrictions


def _journal(conn, pledge_id: int) -> str | None:
    row = conn.execute("SELECT campfire_je_id FROM pledge_journal WHERE pledge_id = %s", (pledge_id,)).fetchone()
    if row is None:
        return None
    return "This pledge's journal is already in Campfire" + (f" (JE {row[0]})" if row[0] else "")


def paid(conn, pledge_id: int) -> tuple[int, Decimal]:
    return conn.execute("SELECT count(DISTINCT coalesce(donation_id, id)), coalesce(sum(amount), 0) FROM gift WHERE pledge_id = %s", (pledge_id,)).fetchone()


def edit_blocker(conn, pledge_id: int) -> str | None:
    if j := _journal(conn, pledge_id):
        return f"{j}, so its amount, schedule and funds are fixed here."
    if pledge_contracts.old_contracts(pledge_contracts.load(conn, pledge_id)):
        return "This pledge was sent as one contract per fund. Replace them with one contract, or remove them, first."
    return None


def delete_blocker(conn, pledge_id: int) -> str | None:
    if j := _journal(conn, pledge_id):
        return f"{j}, so it can't be deleted here."
    n, total = paid(conn, pledge_id)
    if n:
        return f"{n} payment{'s' if n != 1 else ''} ({total:,.2f}) recorded on this pledge, so it can't be deleted."
    return None


def form(conn, pledge: dict) -> dict:
    """The pledge form filled in from the saved pledge. "keep" stands for the split and the
    restriction it has now, which a changed allocation record or donor may no longer give."""
    split, mix = pledge_split.funds(conn, pledge["id"]), pledge_split.pool_mix(conn, pledge["id"])
    pct = format((pledge["discount_rate"] * 100).normalize(), "f")
    return {
        "donor_id": pledge["donor_id"], "fund_id": split[0]["fund_id"],
        "allocation_id": "keep" if len(split) > 1 or pledge["allocation_id"] else "",
        "pledge_date": pledge["pledge_date"].isoformat(), "first_due": pledge["first_due"].isoformat(),
        "total_amount": f"{pledge['total_amount']:,.2f}", "installments": str(pledge["installments"]),
        "frequency": pledge["frequency"], "discount_rate": pct if pledge["discount_rate"] else "",
        "rate_note": pledge["rate_note"] or "", "rate_auto": pledge["rate_source"] == "table",
        "restriction": "keep", "restriction_note": pledge["restriction_note"] or "",
        "contract_name": pledge["contract_name"] or "",
        "custom_allocation": bool(mix), "mix": {k: format(v.normalize(), "f") for k, v in mix.items()},
    }


def kept_split(conn, pledge_id: int) -> dict:
    """The pledge's own split, shaped like an allocation record for the form's picker."""
    return {"id": "keep", "name": "As it is on the pledge", "donor_id": None, "is_default": False,
            "lines": [{"fund_id": f["fund_id"], "pct": float(f["pct"])} for f in pledge_split.funds(conn, pledge_id)]}


def kept_classes(conn, pledge_id: int, fund_ids: list[int]) -> dict[int, str]:
    """Each fund's restriction when the pledge keeps its own. A fund added now takes the pledge's
    restriction if it had one, otherwise the fund's."""
    now = {f["fund_id"]: f["restriction"] for f in pledge_split.funds(conn, pledge_id)}
    set_on_pledge = {c for f, c in now.items() if c != restrictions.fund_class(conn, f)}
    chosen = set_on_pledge.pop() if len(set_on_pledge) == 1 else None
    return {f: now.get(f) or restrictions.resolve(chosen, restrictions.fund_class(conn, f)) for f in fund_ids}


def save(conn, pledge_id: int, values: dict, schedule: list, pcts, mix, classes: dict) -> None:
    """Write the edited pledge. Raises ValueError when it became fixed, or costs less than what's paid."""
    pledge_contracts._lock(conn, pledge_id)
    if why := edit_blocker(conn, pledge_id):
        raise ValueError(why)
    _, got = paid(conn, pledge_id)
    if values["total_amount"] < got:
        raise ValueError(f"{got:,.2f} is already paid on this pledge, so it can't be less than that")
    p = pledge_contracts.load(conn, pledge_id)
    if not pledge_contracts.can_rename(p):
        values = {k: v for k, v in values.items() if k != "contract_name"}
    cols = list(values)  # our own column names, never the form's
    conn.execute(f"UPDATE pledge SET {', '.join(f'{c} = %s' for c in cols)} WHERE id = %s",
                 [*(values[c] for c in cols), pledge_id])
    conn.execute("DELETE FROM pledge_installment WHERE pledge_id = %s", (pledge_id,))
    for r in schedule:
        conn.execute("INSERT INTO pledge_installment (pledge_id, seq, due_date, amount) VALUES (%s, %s, %s, %s)",
                     (pledge_id, r.seq, r.due_date, r.amount))
    pledge_split.save(conn, pledge_id, pcts, mix, classes)
    # Payments already recorded keep their funds, and carry the pledge's restriction (as change_pledge).
    conn.execute("""UPDATE gift g SET restriction = pf.restriction, restriction_note = %s FROM pledge_fund pf
                    WHERE g.pledge_id = %s AND pf.pledge_id = g.pledge_id AND pf.fund_id = g.fund_id
                      AND NOT EXISTS (SELECT 1 FROM gift_transfer t WHERE t.donation_id = coalesce(g.donation_id, g.id))""",
                 (values["restriction_note"], pledge_id))
    made = set(p["made"].values())
    if made:  # one contract covers every fund, including one added now
        pledge_contracts.tie(conn, pledge_id, [f for f, _ in pcts], made.pop())


def delete(conn, pledge_id: int) -> str:
    """Delete the pledge from Lantern. Returns a note for staff."""
    pledge_contracts._lock(conn, pledge_id)
    if why := delete_blocker(conn, pledge_id):
        raise ValueError(why)
    p = pledge_contracts.load(conn, pledge_id)
    linked = pledge_contracts.linked(p)
    conn.execute("DELETE FROM pledge WHERE id = %s", (pledge_id,))
    note = f"Deleted the {p['total_amount']:,.2f} pledge from {p['donor']}."
    return f"{note} {pledge_contracts.still_there(linked)}" if linked else note
