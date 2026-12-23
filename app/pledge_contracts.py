"""Start a pledge's Campfire Revenue 2.0 contract from Lantern.

Dave (2026-12-22): staff shouldn't retype pledges in Campfire. Lantern sends the contract
for the donor's customer with one "Pledge installment" line billed at the pledge's cadence.
It is created as PENDING_REVIEW, so nothing bills until someone makes it active in Campfire.

Campfire takes tags only on the whole contract, not on its lines. So a pledge split across
funds becomes one contract per fund, each carrying that fund's tag, its restriction tag and
the Contribution activity tag (no pool tag: the money isn't in a pool until it's paid and invested).

    POST /rev/api/v1/contracts   (nested lines; payment_term null = due on receipt)

Campfire's docs don't show how to send a custom invoice schedule, so only even schedules
(monthly, quarterly, annual) go through Lantern. Any other schedule is set up in Campfire.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from . import fund_allocations, pledge_split
from . import pledges as pledge_math
from .campfire import CampfireClient
from .posting import line_tags

CONTRACT_PATH = "/rev/api/v1/contracts"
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
    p["schedule"] = _q(conn, "SELECT seq, due_date, amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq",
                       (pledge_id,))
    return p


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
    if p["campfire_contract_id"] and not p["made"] or all(f["fund_id"] in p["made"] for f in p["funds"]):
        return "This pledge already has its Campfire contract" + ("s." if len(p["funds"]) > 1 else ".")
    if p["demo"]:
        return "Sample pledges are never sent to Campfire."
    if not p["campfire_customer_id"]:
        return "Link the donor to a Campfire customer first."
    if not is_even(p):
        return ("This pledge's payments aren't an even monthly, quarterly or annual schedule. Campfire's API "
                "can't take a custom schedule yet, so create this contract in Campfire.")
    return None


def service_end(p: dict) -> date:
    months = pledge_math.MONTHS[p["frequency"]] * int(p["installments"])
    return pledge_math.add_months(p["first_due"], months) - timedelta(days=1)


def payload(p: dict, fund: dict, amount: Decimal, entity_id: int, product_id: int | None, tags: list[int]) -> dict:
    start, end = p["first_due"].isoformat(), service_end(p).isoformat()
    split = len(p["funds"]) > 1
    line = {
        "product_name": "Pledge installment",
        "description": f"Pledge to {fund['fund']}: {p['installments']} {p['frequency']} "
                       f"installment{'s' if p['installments'] != 1 else ''}"
                       + (f" ({format(fund['pct'].normalize(), 'f')}% of a {p['total_amount']:,.2f} pledge)" if split else ""),
        "quantity": 1, "unit_price": float(amount), "transaction_price": float(amount),
        "service_start": start, "service_end": end,
        "billing_cadence": CADENCE[p["frequency"]], "billing_timing": "ADVANCE", "net_terms": 0,
        # As on Dave's hand-made test contract CTR-0000001: unit price = the whole amount, which
        # Campfire spreads over the billing periods. A pledge isn't recurring revenue, so not MRR.
        "invoice_calculation": "FIXED_QUANTITY", "is_mrr": False,
    }
    if product_id:
        line["product"] = product_id
    return {
        "name": f"Pledge {p['id']}: {p['donor']}" + (f" · {fund['fund']}" if split else ""),
        "status": "PENDING_REVIEW", "source": "MANUAL",
        "entity": entity_id, "client": int(p["campfire_customer_id"]), "tags": tags,
        "execution_date": p["pledge_date"].isoformat(), "service_start": start, "service_end": end,
        "currency": "USD", "payment_term": None, "renewal_behavior": "NONE",
        "crm_opportunity_id": f"lantern-pledge-{p['id']}" + (f"-f{fund['fund_id']}" if split else ""),
        "lines": [line],
    }


def contract_tags(conn, fund_id: int) -> list[int]:
    act = _q(conn, "SELECT campfire_tag_id FROM activity_tag WHERE process = 'contribution'")
    extra = [int(act[0]["campfire_tag_id"])] if act and act[0]["campfire_tag_id"] else []
    return line_tags(conn, fund_id, with_pool=False) + extra


def create(conn, client: CampfireClient, pledge_id: int, entity_id: int) -> list[int]:
    """Send one contract per fund not yet sent and remember each id. Raises ContractError for staff."""
    p = load(conn, pledge_id)
    why = blocker(p)
    if why:
        raise ContractError(why)
    product = _q(conn, "SELECT value FROM app_setting WHERE key = 'campfire_pledge_product_id'")
    product_id = int(product[0]["value"]) if product and str(product[0]["value"]).isdigit() else None
    amounts = dict(fund_allocations.split(Decimal(p["total_amount"]), [(f["fund_id"], f["pct"]) for f in p["funds"]]))
    made = []
    for fund in p["funds"]:
        if fund["fund_id"] in p["made"]:
            continue
        body = payload(p, fund, amounts[fund["fund_id"]], entity_id, product_id, contract_tags(conn, fund["fund_id"]))
        resp = client.post(CONTRACT_PATH, json=body)
        if resp.status_code in (401, 403):
            err = ("Campfire refused to create the contract. Add the permission for revenue contracts to the "
                   "Lantern app in Campfire, promote it, then reconnect the workspace.")
        elif resp.status_code not in (200, 201):
            err = f"Campfire returned {resp.status_code} for the contract: {resp.text[:300]}"
        else:
            cid = int(resp.json()["id"])
            conn.execute("INSERT INTO pledge_contract (pledge_id, fund_id, campfire_contract_id) VALUES (%s, %s, %s)",
                         (pledge_id, fund["fund_id"], cid))
            conn.execute("UPDATE pledge SET campfire_contract_id = coalesce(campfire_contract_id, %s), "
                         "campfire_contract_error = NULL WHERE id = %s", (cid, pledge_id))
            made.append(cid)
            continue
        if made:
            err += f" ({len(made)} of the pledge's contracts were created; try again for the rest.)"
        conn.execute("UPDATE pledge SET campfire_contract_error = %s WHERE id = %s", (err, pledge_id))
        raise ContractError(err)
    return made
