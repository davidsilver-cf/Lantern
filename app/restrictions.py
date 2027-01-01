"""Donor restrictions: the net asset class each contribution falls in.

Dave (2026-12-30): the donor record holds a restriction, each new contribution takes it, and
the contribution keeps it until that contribution is updated. Changing the donor's record
leaves older gifts unchanged.

Which restriction wins: the donor's, over the fund's, because only the donor can restrict a
gift. A donor with none set takes each fund's own. A pass-through fund always keeps its own,
since its money was never the organization's.

Updating a gift already in Campfire doesn't touch its journal. A reclassifying entry moves it:

    Dr Released from restriction  (old class)   Cr Released from restriction  (new class)
    Dr the asset it sits in       (new class)   Cr the asset it sits in       (old class)

The asset is Gifts awaiting investment, or Investments in pools once it's invested, so each
class still balances. Valuations and spending still use the fund's own restriction.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from . import gift_journals
from .campfire import CampfireClient
from .journals import CENT, JE_PATH, Entry, Line, resolve_accounts
from .posting import line_tags

CHOICES = {
    "permanent": "Permanently restricted",
    "temporary": "Temporarily restricted",
    "board": "Without donor restrictions",
}
PASS_THROUGH = "pass_through"
LABELS = {**CHOICES, PASS_THROUGH: "Pass-through"}


def parse(value: str) -> str | None:
    """A donor record's choice; blank means each fund's own."""
    value = (value or "").strip()
    if value and value not in CHOICES:
        raise ValueError("Pick a restriction from the list")
    return value or None


def resolve(chosen: str | None, fund_restriction: str) -> str:
    """The class money lands in: the donor's restriction, else the fund's."""
    return fund_restriction if fund_restriction == PASS_THROUGH or not chosen else chosen


def for_new(conn, donor_id: int, choice: str, note: str) -> tuple[str | None, str | None]:
    """What a new gift or pledge form asks for: blank = the donor's, "fund" = each fund's own,
    or a class typed for this one. Returns (restriction, note)."""
    choice, note = (choice or "").strip(), (note or "").strip() or None
    if choice == "fund":
        return None, note
    if choice:
        return parse(choice), note
    row = conn.execute("SELECT restriction, restriction_note FROM donor WHERE id = %s", (donor_id,)).fetchone()
    if row is None:
        raise ValueError("Pick a donor")
    return row[0], note or row[1]


def fund_class(conn, fund_id: int) -> str:
    row = conn.execute("SELECT restriction FROM fund WHERE id = %s", (fund_id,)).fetchone()
    if row is None:
        raise ValueError("Pick a fund from the list")
    return row[0]


def change_gift(conn, gift_id: int, to: str, note: str, reason: str) -> None:
    """Update one contribution's restriction and keep a record of why."""
    from .staff import one

    conn.execute("SELECT 1 FROM gift WHERE id = %s FOR UPDATE", (gift_id,))
    g = one(conn, """SELECT g.pledge_id, g.restriction_note, coalesce(g.restriction, f.restriction) AS restriction,
                            f.restriction AS fund_restriction,
                            EXISTS (SELECT 1 FROM gift_reclass r WHERE r.gift_id = g.id AND r.status = 'posting') AS busy
                     FROM gift g JOIN fund f ON f.id = g.fund_id WHERE g.id = %s""", (gift_id,))
    if g["pledge_id"]:
        raise ValueError("A pledge payment keeps its pledge's restriction.")
    if g["fund_restriction"] == PASS_THROUGH:
        raise ValueError("Money in a pass-through fund can't carry a donor restriction.")
    if g["busy"]:
        raise ValueError("A reclassifying entry for this gift is being posted. Check Campfire first.")
    to = parse(to)
    if not to:
        raise ValueError("Pick a restriction from the list")
    if not reason.strip():
        raise ValueError("Say why the restriction is changing. It is kept with the gift.")
    note = note.strip() or None
    if to == g["restriction"] and note == g["restriction_note"]:
        raise ValueError("Nothing changed: the gift already has that restriction.")
    conn.execute("UPDATE gift SET restriction = %s, restriction_note = %s WHERE id = %s", (to, note, gift_id))
    conn.execute("INSERT INTO gift_restriction_change (gift_id, from_restriction, to_restriction, reason) "
                 "VALUES (%s, %s, %s, %s)", (gift_id, g["restriction"], to, reason.strip()))


def change_pledge(conn, pledge_id: int, choice: str, note: str) -> None:
    """Update a pledge whose journal isn't in Campfire yet, and the payments recorded on it.
    A payment already invested in Campfire keeps the restriction it was posted with."""
    if why := pledge_locked(conn, pledge_id):
        raise ValueError(why)
    chosen = None if choice == "fund" else parse(choice)
    if chosen is None and choice != "fund":
        raise ValueError("Pick a restriction from the list")
    conn.execute("UPDATE pledge SET restriction_note = %s WHERE id = %s", (note.strip() or None, pledge_id))
    conn.execute("""UPDATE pledge_fund pf SET restriction = CASE WHEN f.restriction = %s THEN f.restriction
                                                                ELSE coalesce(%s::text, f.restriction) END
                    FROM fund f WHERE f.id = pf.fund_id AND pf.pledge_id = %s""", (PASS_THROUGH, chosen, pledge_id))
    conn.execute("""UPDATE gift g SET restriction = pf.restriction, restriction_note = %s FROM pledge_fund pf
                    WHERE g.pledge_id = %s AND pf.pledge_id = g.pledge_id AND pf.fund_id = g.fund_id
                      AND NOT EXISTS (SELECT 1 FROM gift_transfer t WHERE t.donation_id = coalesce(g.donation_id, g.id))""",
                 (note.strip() or None, pledge_id))


def pledge_locked(conn, pledge_id: int) -> str | None:
    """Fixed once the journal is posted. A linked contract alone doesn't fix it: the pledge can be
    edited to match the contract (Dave, 2026-12-31)."""
    if conn.execute("SELECT 1 FROM pledge_journal WHERE pledge_id = %s", (pledge_id,)).fetchone():
        return "This pledge's journal is already in Campfire, so its restriction is fixed here."
    return None


# ---------- reclassifying a posted gift ----------

def pending(gift: dict) -> bool:
    """True when Campfire still has the gift in another class. gift is a donation_rows() row."""
    return bool(gift["booked"]) and gift["booked"] != gift["restriction"]


def reclass_blocker(conn, gift: dict) -> str | None:
    if not pending(gift):
        return "Campfire already has this gift in the right class."
    if conn.execute("SELECT 1 FROM gift_reclass WHERE gift_id = %s AND status = 'posting'", (gift["id"],)).fetchone():
        return "Posting started; check Campfire before trying again."
    if conn.execute("SELECT 1 FROM gift_transfer WHERE donation_id = %s AND status = 'posting'",
                    (gift["donation_id"] or gift["id"],)).fetchone():
        return "This gift's move into investments is still posting; check Campfire first."
    return gift_journals.blocker([gift])


def build_reclass(conn, gift: dict, when: date) -> Entry:
    from .staff import rows

    roles = {r["role"]: r for r in rows(conn, "SELECT * FROM account_role")}
    act = rows(conn, "SELECT * FROM activity_tag WHERE process = %s", (gift_journals.PROCESS,))
    act = act[0] if act else {"name": "Contribution", "campfire_tag_id": None}
    extra = [act["campfire_tag_id"]] if act["campfire_tag_id"] else []
    old, new = gift["booked"], gift["restriction"]
    e = Entry(gift_journals.PROCESS, act["name"], act["campfire_tag_id"], when,
              f'Restriction change on gift from {gift["donor"]}, receipt {gift["receipt_number"]}: '
              f"{LABELS[old]} to {LABELS[new]}", f'gift-{gift["id"]}-reclass')

    def add(role, debit, credit, restriction, pool_id=None, with_pool=False, pool=None):
        a = roles[role]
        e.lines.append(Line(gift["fund_id"], gift["fund"], role, a["number"] or "", a["name"] or "", debit, credit,
                            line_tags(conn, gift["fund_id"], pool_id, with_pool, restriction) + extra, restriction, pool))

    zero, amount = Decimal(0), Decimal(gift["amount"]).quantize(CENT)
    add("releases", amount, zero, old)
    add("releases", zero, amount, new)
    invested = gift["method"] == "stock" or rows(
        conn, "SELECT 1 FROM gift_transfer WHERE donation_id = %s AND status = 'posted'",
        (gift["donation_id"] or gift["id"],))
    if invested:
        slices = rows(conn, """SELECT gp.pool_id, gp.amount, p.name AS pool FROM gift_pool gp JOIN pool p ON p.id = gp.pool_id
                               WHERE gp.gift_id = %s ORDER BY gp.amount DESC, gp.pool_id""",
                      (gift["id"],)) or [{"pool_id": None, "amount": amount, "pool": None}]
        for s in slices:
            a = Decimal(s["amount"]).quantize(CENT)
            add("investments", a, zero, new, s["pool_id"], True, s["pool"])
            add("investments", zero, a, old, s["pool_id"], True, s["pool"])
    else:
        add("suspense", amount, zero, new)
        add("suspense", zero, amount, old)
    return e


def post_reclass(conn, client: CampfireClient, gift: dict, campfire_accounts: list[dict], entity_id: int,
                 when: date) -> Entry:
    """Post the entry that moves a posted gift into its updated class, once per change."""
    if why := reclass_blocker(conn, gift):
        raise gift_journals.NotPostable(why)
    if when < gift["gift_date"]:
        raise gift_journals.NotPostable("The entry date can't be before the gift date.")
    e = build_reclass(conn, gift, when)
    ids = resolve_accounts(campfire_accounts, [e])
    claimed = conn.execute(
        "INSERT INTO gift_reclass (gift_id, from_restriction, to_restriction, entry_date) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT DO NOTHING RETURNING id", (gift["id"], gift["booked"], gift["restriction"], when)).fetchone()
    if claimed is None:
        e.status = "posting"
        return e
    rid = claimed[0]
    resp = client.post(JE_PATH, json=gift_journals.payload(e, entity_id, ids, rid, int(gift["campfire_customer_id"]), "gr"))
    if resp.status_code in (200, 201):
        e.status, e.campfire_je_id = "posted", int(resp.json()["id"])
        conn.execute("UPDATE gift_reclass SET status = 'posted', campfire_je_id = %s, posted_at = now() WHERE id = %s",
                     (e.campfire_je_id, rid))
    else:
        e.status, e.error = "failed", f"Campfire returned {resp.status_code}: {resp.text[:300]}"
        conn.execute("DELETE FROM gift_reclass WHERE id = %s", (rid,))
    return e
