"""Start a pledge's Campfire Revenue 2.0 contract from Lantern.

Dave (2026-12-22): staff shouldn't retype pledges in Campfire. Lantern sends the contract
for the donor's customer with one "Pledge installment" line billed at the pledge's cadence.
It is created as PENDING_REVIEW, so nothing bills until someone makes it active in Campfire.

Dave (2026-12-30): a pledge is ONE contract, with a line per fund. Campfire's API documents tags only
on the whole contract, not on its lines (its screen shows line tags), so each line names its
fund in its description and also sends that fund's tags, and
the contract carries the tags every fund shares (the Contribution activity tag, and the
restriction when all funds have the same one). A one-fund pledge also carries its fund tag.
No pool tag: the money isn't in a pool until it's paid and invested. Lantern's own pledge
journal carries the full fund tags.

A pledge sent before this as one contract per fund can be replaced by one contract
(combine), as long as Campfire hasn't invoiced any of the old ones.

    POST /rev/api/v1/contracts   (nested lines; payment_term null = due on receipt)

Uneven schedules go as a custom schedule (Campfire Revenue 2.0 API reference, Dec 2026).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import httpx

from . import fund_allocations, pledge_split
from . import pledges as pledge_math
from .campfire import CampfireClient
from .pledge_journals import pledge_tags

CONTRACT_PATH = "/rev/api/v1/contracts"
NAME_MAX = 200
CADENCE = {"monthly": "MONTHLY", "quarterly": "QUARTERLY", "annual": "ANNUAL"}


class ContractError(Exception):
    pass


def _q(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def load(conn, pledge_id: int) -> dict:
    found = _q(conn, """
        SELECT p.*, d.name AS donor, d.demo, d.campfire_customer_id, f.number AS fund_number, f.name AS fund
        FROM pledge p JOIN donor d ON d.id = p.donor_id JOIN fund f ON f.id = p.fund_id WHERE p.id = %s
    """, (pledge_id,))
    if not found:
        raise ContractError("No such pledge.")
    p = found[0]
    p["funds"] = pledge_split.funds(conn, pledge_id)
    p["made"] = {r["fund_id"]: r["campfire_contract_id"] for r in _q(
        conn, "SELECT fund_id, campfire_contract_id FROM pledge_contract WHERE pledge_id = %s", (pledge_id,))}
    # Earlier pledges that would get the same contract name. Matched on the donor's name, not the donor
    # record, because two records can share a name.
    p["same_day"] = _q(conn, """
        SELECT count(*) AS n FROM pledge o JOIN donor d ON d.id = o.donor_id
        WHERE d.name = %s AND o.pledge_date = %s AND o.id < %s AND d.demo = %s
    """, (p["donor"], p["pledge_date"], pledge_id, p["demo"]))[0]["n"]
    p["schedule"] = _q(conn, "SELECT seq, due_date, amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq",
                       (pledge_id,))
    return p


def default_name(p: dict) -> str:
    """Donor and pledge date (Dave, 2026-12-31), since staff don't know the pledge number.
    A donor's second pledge on the same day gets "(2)" at the end."""
    name = f"{p['donor']} Pledge {p['pledge_date'].isoformat()}"
    return f"{name} ({p['same_day'] + 1})" if p.get("same_day") else name


def contract_name(p: dict) -> str:
    """The contract's name in Campfire: the one staff typed, or the default."""
    return p.get("contract_name") or default_name(p)


def clean_name(text: str) -> str | None:
    """A typed contract name on one line, or None for the default. Raises ValueError when too long."""
    name = " ".join((text or "").split())
    if len(name) > NAME_MAX:
        raise ValueError(f"Keep the contract name to {NAME_MAX} characters")
    return name or None


def can_rename(p: dict) -> bool:
    """The name is Lantern's to set until the pledge has its contract; after that it's changed in Campfire."""
    return bool(old_contracts(p)) or not (p["campfire_contract_id"] or p["made"] or p.get("campfire_contract_number"))


def rename(conn, pledge_id: int, text: str) -> None:
    """Save staff's own contract name. Blank, or the default itself, goes back to the default."""
    _lock(conn, pledge_id)
    p = load(conn, pledge_id)
    if not can_rename(p):
        raise ValueError("This pledge already has its Campfire contract. Rename it in Campfire.")
    name = clean_name(text)
    conn.execute("UPDATE pledge SET contract_name = %s WHERE id = %s",
                 (None if name == default_name(p) else name, pledge_id))


def is_even(p: dict) -> bool:
    """True when the saved schedule is the plain split Campfire can bill on its own."""
    if p["frequency"] not in CADENCE:
        return False
    expected = [(r.due_date, r.amount) for r in pledge_math.schedule(
        Decimal(p["total_amount"]), int(p["installments"]), p["frequency"], p["first_due"], p["pledge_date"],
        Decimal(0))]
    return expected == [(r["due_date"], Decimal(r["amount"])) for r in p["schedule"]]


def blocker(p: dict) -> str | None:
    """Why the pledge can't be sent, or None."""
    if old_contracts(p):
        return "This pledge was sent as one contract per fund. Replace them with one contract below."
    if p["campfire_contract_id"] or p["made"] or p.get("campfire_contract_number"):
        made = p.get("campfire_contract_number") or p["campfire_contract_id"] or next(iter(p["made"].values()))
        return f"This pledge already has its Campfire contract, {made}."
    if p["demo"]:
        return "Sample pledges are never sent to Campfire."
    if not p["campfire_customer_id"]:
        return "Link the donor to a Campfire customer first."
    return None


def service_end(p: dict) -> date:
    """The day before the next payment would fall due; for an uneven schedule, the last due date."""
    if p["frequency"] in pledge_math.MONTHS:
        months = pledge_math.MONTHS[p["frequency"]] * int(p["installments"])
        end = pledge_math.add_months(p["first_due"], months) - timedelta(days=1)
    else:
        end = p["first_due"]
    last = max((r["due_date"] for r in p.get("schedule") or []), default=end)
    return max(end, last)


def fund_label(conn, fund_id: int) -> str:
    r = _q(conn, "SELECT number, name FROM fund WHERE id = %s", (fund_id,))[0]
    return f"{r['number']} {r['name']}"


def _shares(p: dict) -> dict[int, list[tuple[date, Decimal]]]:
    """Each fund's share of each installment, by the pledge's split: (due date, amount)."""
    pcts = [(f["fund_id"], f["pct"]) for f in p["funds"]]
    out: dict[int, list] = {f["fund_id"]: [] for f in p["funds"]}
    for r in p["schedule"]:
        for fund_id, a in fund_allocations.split(Decimal(r["amount"]), pcts):
            out[fund_id].append((r["due_date"], a))
    return out


def payload(p: dict, amounts: dict, entity_id: int, product_id: int | None, tags: list[int],
            labels: dict, line_tags: dict | None = None) -> dict:
    """One contract for the pledge, one line per fund. An even schedule bills at the pledge's
    cadence; any other schedule is sent as a custom schedule: each installment's date, and each
    fund's share of it on that fund's line (Campfire Revenue 2.0 API reference, Dec 2026)."""
    start, end = p["first_due"].isoformat(), service_end(p).isoformat()
    split = len(p["funds"]) > 1
    custom = not is_even(p)
    shares = _shares(p) if custom else {}
    lines, schedule = [], []
    for fund in p["funds"]:
        key = f"fund-{fund['fund_id']}"
        amount = sum((a for _, a in shares[fund["fund_id"]]), Decimal(0)) if custom else amounts[fund["fund_id"]]
        line = {
            "key": key,
            "product_name": "Pledge installment",
            "description": f"Fund {labels[fund['fund_id']]}: {p['installments']} {p['frequency']} "
                           f"installment{'s' if p['installments'] != 1 else ''}"
                           + (f" ({format(fund['pct'].normalize(), 'f')}% of a {p['total_amount']:,.2f} pledge)"
                              if split else ""),
            "quantity": 1, "unit_price": float(amount), "transaction_price": float(amount),
            "service_start": start, "service_end": end,
            "billing_cadence": "CUSTOM" if custom else CADENCE[p["frequency"]], "billing_timing": "ADVANCE",
            "net_terms": 0,
            # As on Dave's hand-made test contract CTR-0000001: unit price = the whole amount, which
            # Campfire spreads over the billing periods. A pledge isn't recurring revenue, so not MRR.
            "invoice_calculation": "FIXED_QUANTITY", "is_mrr": False,
        }
        if product_id:
            line["product"] = product_id
        if line_tags:
            # Contract lines take tags (an array of tag ids) like the contract does.
            line["tags"] = line_tags[fund["fund_id"]]
        lines.append(line)
        for n, (due, a) in enumerate(shares.get(fund["fund_id"], []), 1):
            schedule.append({"line_key": key, "ordinal": n, "invoice_date": due.isoformat(), "amount": float(a)})
    body = {
        "name": contract_name(p),
        "status": "PENDING_REVIEW", "source": "MANUAL",
        "entity": entity_id, "client": int(p["campfire_customer_id"]), "tags": tags,
        "execution_date": p["pledge_date"].isoformat(), "service_start": start, "service_end": end,
        "currency": "USD", "payment_term": None, "renewal_behavior": "NONE",
        "crm_opportunity_id": f"lantern-pledge-{p['id']}",
        # Unique per customer when set, so Campfire itself refuses a second contract for the pledge.
        "custom_contract_id": f"lantern-pledge-{p['id']}",
        "lines": lines,
    }
    if schedule:
        body["custom_schedule"] = schedule
    return body


def contract_tags(conn, funds: list[dict]) -> list[int]:
    """The tags every fund of the pledge shares, as the pledge journal tags them (so a pledge
    without donor restrictions shows as time-restricted). One fund: all its tags."""
    act = _q(conn, "SELECT campfire_tag_id FROM activity_tag WHERE process = 'contribution'")
    extra = [int(act[0]["campfire_tag_id"])] if act and act[0]["campfire_tag_id"] else []
    sets = [pledge_tags(conn, f, extra) for f in funds]
    first = sets[0]
    return [t for t in first if all(t in s for s in sets[1:])]


def _send(conn, client: CampfireClient, p: dict, entity_id: int) -> int:
    product = _q(conn, "SELECT value FROM app_setting WHERE key = 'campfire_pledge_product_id'")
    product_id = int(product[0]["value"]) if product and str(product[0]["value"]).isdigit() else None
    amounts = dict(fund_allocations.split(Decimal(p["total_amount"]), [(f["fund_id"], f["pct"]) for f in p["funds"]]))
    ids = [f["fund_id"] for f in p["funds"]]
    act = _q(conn, "SELECT campfire_tag_id FROM activity_tag WHERE process = 'contribution'")
    extra = [int(act[0]["campfire_tag_id"])] if act and act[0]["campfire_tag_id"] else []
    body = payload(p, amounts, entity_id, product_id, contract_tags(conn, p["funds"]), {f: fund_label(conn, f) for f in ids},
                   {f["fund_id"]: pledge_tags(conn, f, extra) for f in p["funds"]})
    resp = None
    try:
        resp = client.post(CONTRACT_PATH, json=body)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        err = "Lantern couldn't reach Campfire, so the contract wasn't created. Try again in a minute."
    except httpx.HTTPError:
        err = ("Campfire didn't answer in time, so Lantern can't tell whether it created the contract. Before you try "
               f"again, look in Campfire under Revenue for \"{body['name']}\".")
    if resp is None:
        pass
    elif resp.status_code in (401, 403):
        needed = resp.headers.get("WWW-Authenticate", "")
        err = ("Campfire refused to create the contract (" + str(resp.status_code)
               + (f": {needed}" if needed else "") + "). Check the Lantern app in Campfire has Contracts "
               "(Revenue) at Write and is promoted, then reconnect the workspace on the Campfire page."
               + (f" Campfire said: {resp.text[:200]}" if resp.text and not needed else ""))
    elif resp.status_code in (400, 409) and "custom_contract_id" in resp.text:
        err = (f"Campfire already has a contract made from this pledge (lantern-pledge-{p['id']}), so it refused a "
               "second one. Link that contract below, or delete it in Campfire first.")
    elif resp.status_code not in (200, 201):
        err = f"Campfire returned {resp.status_code} for the contract: {resp.text[:300]}"
    else:
        made = resp.json()
        cid = int(made["id"])
        conn.execute("UPDATE pledge SET campfire_contract_number = %s, campfire_activation_note = %s WHERE id = %s",
                     (made.get("contract_number"), activation_blocker(client, cid), p["id"]))
        return cid
    conn.execute("UPDATE pledge SET campfire_contract_error = %s WHERE id = %s", (err, p["id"]))
    raise ContractError(err)


def activation_blocker(client: CampfireClient, contract_id: int) -> str | None:
    """Why Campfire would keep the new contract pending when someone approves it, or None.
    GET /rev/api/v1/contracts/{id}/activation-check. Read only; a failed read is not an error."""
    try:
        resp = client.get(f"{CONTRACT_PATH}/{contract_id}/activation-check")
        return (resp.json() or {}).get("blocker") if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def tie(conn, pledge_id: int, fund_ids: list[int], cid: int) -> None:
    """Every fund of the pledge is on this one contract."""
    conn.execute("DELETE FROM pledge_contract WHERE pledge_id = %s", (pledge_id,))
    for f in fund_ids:
        conn.execute("INSERT INTO pledge_contract (pledge_id, fund_id, campfire_contract_id) VALUES (%s, %s, %s)",
                     (pledge_id, f, cid))


def _remember(conn, pledge_id: int, fund_ids: list[int], cid: int) -> None:
    tie(conn, pledge_id, fund_ids, cid)
    conn.execute("UPDATE pledge SET campfire_contract_id = %s, campfire_contract_error = NULL WHERE id = %s",
                 (cid, pledge_id))


def _lock(conn, pledge_id: int) -> None:
    """One request at a time per pledge: a second click waits here, then sees the first one's contract."""
    conn.execute("SELECT 1 FROM pledge WHERE id = %s FOR UPDATE", (pledge_id,))


def create(conn, client: CampfireClient, pledge_id: int, entity_id: int) -> int:
    """Send the pledge's one contract and remember its id. Raises ContractError for staff."""
    _lock(conn, pledge_id)
    p = load(conn, pledge_id)
    why = blocker(p)
    if why:
        raise ContractError(why)
    cid = _send(conn, client, p, entity_id)
    _remember(conn, pledge_id, [f["fund_id"] for f in p["funds"]], cid)
    return cid


def old_contracts(p: dict) -> list[int]:
    """The per-fund contracts of a pledge sent before pledges became one contract, or []."""
    ids = sorted(set(p["made"].values()))
    partial = ids and not all(f["fund_id"] in p["made"] for f in p["funds"])
    return ids if len(ids) > 1 or partial else []


def combine(conn, client: CampfireClient, pledge_id: int, entity_id: int) -> tuple[int, list[int]]:
    """Replace a pledge's per-fund contracts with one contract. Refused once Campfire has invoiced
    any of them (read invoices first). Lantern doesn't delete the old contracts in Campfire;
    returns the new id and the old ones for staff to delete there."""
    _lock(conn, pledge_id)
    p = load(conn, pledge_id)
    old = old_contracts(p)
    if not old:
        raise ContractError("This pledge already has one contract.")
    billed = conn.execute("SELECT count(*) FROM campfire_invoice WHERE revenue_contract = ANY(%s)", (old,)).fetchone()[0]
    if billed:
        raise ContractError("Campfire has already invoiced this pledge's contracts, so they stay as they are.")
    if p["demo"] or not p["campfire_customer_id"]:
        raise ContractError(blocker(p) or "This pledge can't be sent to Campfire.")
    cid = _send(conn, client, p, entity_id)
    for o in old:
        conn.execute("INSERT INTO pledge_contract_retired (pledge_id, campfire_contract_id) VALUES (%s, %s) "
                     "ON CONFLICT DO NOTHING", (pledge_id, o))
    _remember(conn, pledge_id, [f["fund_id"] for f in p["funds"]], cid)
    return cid, old


def retired(conn, pledge_id: int) -> list[int]:
    return [r["campfire_contract_id"] for r in _q(
        conn, "SELECT campfire_contract_id FROM pledge_contract_retired WHERE pledge_id = %s ORDER BY 1", (pledge_id,))]


# ---------- set up by hand in Campfire ----------
# Campfire's app permissions (2026-12-30) cover only the older Revenue Recognition contracts,
# not Revenue v2 contracts, so an app can't create a v2 contract. Until it can, Lantern shows
# exactly what to enter in Campfire, and staff link the saved contract by its id, URL or number.

def tag_names(conn, ids: list[int]) -> list[str]:
    names = {}
    for sql in ("SELECT campfire_tag_id, number || ' ' || name FROM fund",
                "SELECT campfire_tag_id, tag_name FROM restriction_tag", "SELECT campfire_tag_id, name FROM activity_tag"):
        for tid, name in conn.execute(sql).fetchall():
            if tid is not None:
                names[int(tid)] = name
    return [names.get(int(t), f"tag {t}") for t in ids]


def setup_sheet(conn, pledge_id: int) -> dict:
    """What to type into Campfire for this pledge's contract: the same contract Lantern would send."""
    p = load(conn, pledge_id)
    amounts = dict(fund_allocations.split(Decimal(p["total_amount"]), [(f["fund_id"], f["pct"]) for f in p["funds"]]))
    ids = [f["fund_id"] for f in p["funds"]]
    act = _q(conn, "SELECT campfire_tag_id FROM activity_tag WHERE process = 'contribution'")
    extra = [int(act[0]["campfire_tag_id"])] if act and act[0]["campfire_tag_id"] else []
    body = payload(p, amounts, 0, None, contract_tags(conn, p["funds"]), {f: fund_label(conn, f) for f in ids},
                   {f["fund_id"]: pledge_tags(conn, f, extra) for f in p["funds"]})
    return {
        "customer": p["donor"], "customer_id": p["campfire_customer_id"], "name": body["name"],
        "execution_date": body["execution_date"], "service_start": body["service_start"],
        "service_end": body["service_end"], "tags": tag_names(conn, body["tags"]),
        "lines": [{"description": l["description"], "amount": Decimal(str(l["transaction_price"])).quantize(Decimal("0.01")),
                   "cadence": l["billing_cadence"].replace("_", " ").title(), "tags": tag_names(conn, l["tags"])}
                  for l in body["lines"]],
        "schedule": [{"fund": next(l["description"].split(":")[0] for l in body["lines"] if l["key"] == e["line_key"]),
                      "date": e["invoice_date"], "amount": Decimal(str(e["amount"])).quantize(Decimal("0.01"))}
                     for e in body.get("custom_schedule", [])],
    }


def parse_link(text: str) -> tuple[int | None, str | None]:
    """A contract id (digits, or the number in a Campfire URL) or a contract number like CTR-0000002."""
    import re

    t = (text or "").strip()
    if "/" in t:  # a pasted link: the number after "contracts/", whatever tab or filter follows it
        t = re.split(r"[?#]", t)[0]
        if m := re.search(r"contracts?/(\d+)", t):
            return int(m.group(1)), None
    m = re.fullmatch(r"(?i)(CTR-\d+)", t)
    if m:
        return None, m.group(1).upper()
    nums = re.findall(r"\d+", t)
    return (int(nums[-1]), None) if nums else (None, None)


def link(conn, pledge_id: int, text: str) -> str:
    """Tie the pledge (all its funds) to a contract made in Campfire, in place of any it had.
    Returns a note for staff. Raises ValueError when the text names no contract."""
    _lock(conn, pledge_id)
    cid, number = parse_link(text)
    if cid is None and number is None:
        raise ValueError("Paste the contract's link, id or number (CTR-...). To unlink it, use Remove from this pledge.")
    if cid is None and number:
        found = _q(conn, "SELECT revenue_contract FROM campfire_invoice WHERE contract_label LIKE %s "
                         "AND revenue_contract IS NOT NULL LIMIT 1", (number + "%",))
        cid = int(found[0]["revenue_contract"]) if found else None
    # The last try's error and Campfire's approval note were about the earlier contract.
    conn.execute("UPDATE pledge SET campfire_contract_number = %s, campfire_contract_error = NULL, "
                 "campfire_activation_note = NULL WHERE id = %s", (number, pledge_id))
    if cid is None:
        conn.execute("DELETE FROM pledge_contract WHERE pledge_id = %s", (pledge_id,))
        conn.execute("UPDATE pledge SET campfire_contract_id = NULL WHERE id = %s", (pledge_id,))
        return (f"Saved {number}. Lantern ties it to its invoices the first time Read from Campfire finds one, "
                "or paste the contract's link from Campfire instead.")
    _remember(conn, pledge_id, [f["fund_id"] for f in pledge_split.funds(conn, pledge_id)], cid)
    return f"Linked Campfire contract {number or cid}."


def linked(p: dict) -> list[str]:
    """What staff know the pledge's contract(s) by, or [] when it has none. p is a load() row."""
    ids = sorted(set(p["made"].values()) | ({p["campfire_contract_id"]} if p["campfire_contract_id"] else set()))
    number = p.get("campfire_contract_number")
    if number and len(ids) <= 1:
        return [f"{number} (id {ids[0]})" if ids else number]
    return [str(i) for i in ids]


def still_there(names: list[str]) -> str:
    many = len(names) != 1
    return (f"Contract{'s' if many else ''} {', '.join(names)} {'are' if many else 'is'} still in Campfire. If "
            f"{'they' if many else 'it'} shouldn't bill, delete or end {'them' if many else 'it'} there.")


def unlink(conn, pledge_id: int) -> str:
    """Put the pledge back to having no contract. Nothing changes in Campfire. Returns a note for staff."""
    _lock(conn, pledge_id)
    names = linked(load(conn, pledge_id))
    if not names:
        raise ValueError("This pledge has no contract to remove.")
    conn.execute("DELETE FROM pledge_contract WHERE pledge_id = %s", (pledge_id,))
    conn.execute("UPDATE pledge SET campfire_contract_id = NULL, campfire_contract_number = NULL, "
                 "campfire_contract_error = NULL, campfire_activation_note = NULL WHERE id = %s", (pledge_id,))
    return f"Removed from this pledge. {still_there(names)}"


def resolve_numbers(conn) -> None:
    """After reading invoices: tie pledges saved with only a contract number to that contract."""
    for r in _q(conn, "SELECT id, campfire_contract_number AS n FROM pledge "
                      "WHERE campfire_contract_number IS NOT NULL AND campfire_contract_id IS NULL"):
        link(conn, r["id"], r["n"])
