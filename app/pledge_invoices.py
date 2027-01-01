"""Read pledge installments back from Campfire (read only).

A pledge is billed by a Campfire Revenue 2.0 contract for the donor's customer; Campfire
raises the installment invoices and records the payments. Lantern never posts those
(Dave, 2026-12-20) but shows them on the pledge: which installments were invoiced, what
was paid and when.

    GET /coa/api/v1/invoice?client=<customer>&contract_linked=true   (invoices:read)
    GET /coa/api/v1/invoice-payments?invoice_id=<id>                  (invoice_payments:read)
"""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from .campfire import CampfireClient
from .config import CAMPFIRE_APP_BASE

INVOICE_PATH = "/coa/api/v1/invoice"
PAYMENT_PATH = "/coa/api/v1/invoice-payments"
PAGE_SIZE = 200
MAX_PAGES = 50


class InvoiceError(Exception):
    pass


def invoice_url(invoice_id: int) -> str:
    """The invoice's page in Campfire."""
    return f"{CAMPFIRE_APP_BASE}/accounting/invoices/{int(invoice_id)}"


def contract_url(contract_id: int) -> str:
    """The Revenue 2.0 contract's page in Campfire."""
    return f"{CAMPFIRE_APP_BASE}/revenue/contracts/{int(contract_id)}"


def _pages(client: CampfireClient, path: str, params: dict, scope: str) -> list[dict]:
    out: list[dict] = []
    url, query = path, {**params, "limit": PAGE_SIZE, "cursor": ""}
    for _ in range(MAX_PAGES):
        resp = client.get(url, params=query)
        if resp.status_code == 403:
            raise InvoiceError(f"Campfire refused to share invoices. Add the {scope} permission to the Lantern "
                               "app in Campfire, promote it, then reconnect the workspace.")
        if resp.status_code != 200:
            raise InvoiceError(f"Campfire returned {resp.status_code} reading {path}.")
        body = resp.json()
        out.extend(body.get("results", []))
        nxt = body.get("next")
        if not nxt:
            return out
        parts = urlsplit(nxt)
        url, query = parts.path + (f"?{parts.query}" if parts.query else ""), None
    raise InvoiceError("Campfire returned more pages than Lantern reads at once.")


def _money(v) -> Decimal:
    return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def _lines(inv: dict) -> list[dict] | None:
    """An invoice's lines as Lantern keeps them, or None if Campfire didn't send any."""
    if not inv.get("lines"):
        return None
    return [{"amount": str(_money(l.get("amount"))),
             "tags": sorted({int(t["id"] if isinstance(t, dict) else t) for t in l.get("tags") or l.get("tag_ids") or []})}
            for l in inv["lines"]]


def known(conn, tenant_id: int, customer_id: int) -> dict[int, tuple]:
    """What Lantern has saved for each of the customer's invoices, to spot what changed. The last
    value says whether the saved payments already add up to what the invoice says was paid."""
    return {r[0]: r[1:] for r in conn.execute("""
        SELECT i.id, i.revenue_contract, i.contract_label, i.invoice_number, i.invoice_date, i.due_date,
               i.total_amount, i.amount_paid, i.amount_due, i.status, i.paid_date,
               i.lines, i.amount_paid = coalesce((SELECT sum(p.amount) FROM campfire_invoice_payment p
                                         WHERE p.invoice_id = i.id AND p.voided_date IS NULL), 0)
        FROM campfire_invoice i WHERE i.tenant_id = %s AND i.client_id = %s
    """, (tenant_id, customer_id)).fetchall()}


def fetch(client: CampfireClient, customer_id: int, saved: dict[int, tuple] | None = None) -> tuple[list, dict]:
    """The customer's contract-linked invoices, and payments by invoice id. Uses no database connection.
    With what's saved, payments are only read for an invoice whose paid amount or date moved."""
    invoices = [i for i in _pages(client, INVOICE_PATH, {"client": customer_id, "contract_linked": "true"},
                                  "invoices:read") if not i.get("is_deleted")]
    payments = {}
    for inv in invoices:
        iid, paid = int(inv["id"]), _money(inv.get("amount_paid"))
        old = (saved or {}).get(iid)
        if old and old[-1] and old[6] == paid and str(old[9] or "") == str(inv.get("paid_date") or ""):
            continue
        if paid or inv.get("paid_date") or (old and old[6]):
            payments[iid] = _pages(client, PAYMENT_PATH, {"invoice_id": iid}, "invoice_payments:read")
    return invoices, payments


def save(conn, tenant_id: int, customer_id: int, invoices: list[dict], payments: dict[int, list]) -> None:
    """Make Lantern's copy match what was read. Invoices Campfire no longer lists are dropped."""
    # Two pages open at once would otherwise update the same rows against each other.
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (customer_id,))
    ids = [int(i["id"]) for i in invoices]
    gone = [r[0] for r in conn.execute("DELETE FROM campfire_invoice WHERE tenant_id = %s AND client_id = %s "
                                       "AND NOT id = ANY(%s) RETURNING id", (tenant_id, customer_id, ids)).fetchall()]
    conn.execute("DELETE FROM campfire_invoice_payment WHERE invoice_id = ANY(%s)", (gone,))
    for inv in invoices:
        number = inv.get("revenue_contract_number")
        name = inv.get("revenue_contract_name")
        label = " · ".join(str(x) for x in (number, name) if x) or None
        conn.execute("""
            INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, contract_label, invoice_number,
                invoice_date, due_date, total_amount, amount_paid, amount_due, status, paid_date, lines)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET revenue_contract = EXCLUDED.revenue_contract,
                contract_label = EXCLUDED.contract_label, invoice_number = EXCLUDED.invoice_number,
                invoice_date = EXCLUDED.invoice_date, due_date = EXCLUDED.due_date,
                total_amount = EXCLUDED.total_amount, amount_paid = EXCLUDED.amount_paid,
                amount_due = EXCLUDED.amount_due, status = EXCLUDED.status, paid_date = EXCLUDED.paid_date,
                lines = EXCLUDED.lines, synced_at = now()
        """, (int(inv["id"]), tenant_id, customer_id, inv.get("revenue_contract"), label, inv.get("invoice_number"),
              inv.get("invoice_date"), inv.get("due_date"), _money(inv.get("total_amount")),
              _money(inv.get("amount_paid")), _money(inv.get("amount_due")), inv.get("status"),
              inv.get("paid_date"), None if (found := _lines(inv)) is None else Jsonb(found)))
    for invoice_id, found in payments.items():
        for p in found:
            conn.execute("""
                INSERT INTO campfire_invoice_payment (id, invoice_id, amount, payment_date, payment_type, voided_date)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET amount = EXCLUDED.amount, payment_date = EXCLUDED.payment_date,
                    payment_type = EXCLUDED.payment_type, voided_date = EXCLUDED.voided_date, synced_at = now()
            """, (int(p["id"]), invoice_id, _money(p.get("amount")), p.get("payment_date"),
                  p.get("payment_type"), p.get("voided_date")))
        conn.execute("DELETE FROM campfire_invoice_payment WHERE invoice_id = %s AND NOT id = ANY(%s)",
                     (invoice_id, [int(p["id"]) for p in found]))


def refresh(conn, client: CampfireClient, tenant_id: int, customer_id: int) -> int:
    """Copy the customer's contract-linked invoices and all their payments. Returns the invoice count."""
    invoices, payments = fetch(client, customer_id)
    save(conn, tenant_id, customer_id, invoices, payments)
    return len(invoices)


def contracts_for(conn, customer_id: int) -> list[dict]:
    """The Revenue 2.0 contracts seen on the customer's invoices, to link a pledge to one."""
    from .staff import rows

    return rows(conn, """
        SELECT revenue_contract AS id, max(contract_label) AS label, count(*) AS invoices, sum(total_amount) AS billed
        FROM campfire_invoice WHERE client_id = %s AND revenue_contract IS NOT NULL
        GROUP BY revenue_contract ORDER BY revenue_contract
    """, (customer_id,))


def for_contract(conn, contract_id: int | list[int]) -> dict:
    """Invoices and live payments of a pledge's contract(s), with totals."""
    ids = list(contract_id) if isinstance(contract_id, (list, tuple)) else [contract_id]
    from .staff import rows

    invoices = rows(conn, """SELECT * FROM campfire_invoice WHERE revenue_contract = ANY(%s)
                             AND coalesce(status, '') NOT IN ('voided', 'VOIDED') ORDER BY invoice_date, id""",
                    (ids,))
    payments = rows(conn, """
        SELECT p.*, i.invoice_number FROM campfire_invoice_payment p JOIN campfire_invoice i ON i.id = p.invoice_id
        WHERE i.revenue_contract = ANY(%s) AND p.voided_date IS NULL ORDER BY p.payment_date, p.id
    """, (ids,))
    synced = rows(conn, "SELECT max(synced_at) AS at FROM campfire_invoice WHERE revenue_contract = ANY(%s)", (ids,))
    return {"invoices": invoices, "payments": payments,
            "billed": sum((i["total_amount"] for i in invoices), Decimal(0)),
            "collected": sum((p["amount"] for p in payments), Decimal(0)),
            "synced": synced[0]["at"] if synced else None}


def match_schedule(schedule: list[dict], invoices: list[dict]) -> tuple[dict[int, list[dict]], list[dict]]:
    """Pair each installment with the invoice that bills it: ({seq: invoices}, invoices left over).

    A pair needs the invoice date to be the installment's due date and the amounts to agree. Several
    invoices on one day count together, since a pledge with a contract per fund gets one from each.
    Anything less certain stays unpaired, so a payment never links to the wrong invoice.
    """
    by_day: dict = {}
    for i in invoices:
        by_day.setdefault(i["invoice_date"], []).append(i)
    matched: dict[int, list[dict]] = {}
    for r in schedule:
        day = by_day.get(r["due_date"], [])
        same_day = [x for x in schedule if x["due_date"] == r["due_date"]]
        if day and len(same_day) == 1 and sum(i["total_amount"] for i in day) == r["amount"]:
            matched[r["seq"]] = day
    used = {i["id"] for day in matched.values() for i in day}
    return matched, [i for i in invoices if i["id"] not in used]


def for_donor(conn, donor_id: int, customer_id: int | None) -> dict:
    """The donor's contracts (from their pledges and from the invoices read) and contract invoices."""
    from .staff import rows

    invoices = rows(conn, """SELECT * FROM campfire_invoice WHERE client_id = %s AND revenue_contract IS NOT NULL
                             AND lower(coalesce(status, '')) <> 'voided' ORDER BY invoice_date DESC, id DESC""",
                    (customer_id,)) if customer_id else []
    contracts: dict = {}

    def contract(key, cid, label):
        return contracts.setdefault(key, {"id": cid, "label": label, "pledges": [], "invoices": 0,
                                          "billed": Decimal(0), "paid": Decimal(0)})

    for i in invoices:
        c = contract(i["revenue_contract"], i["revenue_contract"], None)
        c["label"] = c["label"] or i["contract_label"]
        c["invoices"] += 1
        c["billed"] += i["total_amount"]
        c["paid"] += i["amount_paid"]
    for p in rows(conn, """
        SELECT DISTINCT p.id, p.pledge_date, p.campfire_contract_number AS number,
               coalesce(pc.campfire_contract_id, p.campfire_contract_id) AS contract_id
        FROM pledge p LEFT JOIN pledge_contract pc ON pc.pledge_id = p.id
        WHERE p.donor_id = %s ORDER BY p.pledge_date, p.id
    """, (donor_id,)):
        if not p["contract_id"] and not p["number"]:
            continue
        c = contract(p["contract_id"] or p["number"], p["contract_id"], p["number"])
        c["pledges"].append(p)
    for c in contracts.values():
        c["label"] = c["label"] or f"Contract {c['id']}"
    synced = rows(conn, "SELECT max(synced_at) AS at FROM campfire_invoice WHERE client_id = %s", (customer_id,)) \
        if customer_id else []
    return {"contracts": list(contracts.values()), "invoices": invoices, "synced": synced[0]["at"] if synced else None}
