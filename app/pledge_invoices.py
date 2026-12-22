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

from .campfire import CampfireClient

INVOICE_PATH = "/coa/api/v1/invoice"
PAYMENT_PATH = "/coa/api/v1/invoice-payments"
PAGE_SIZE = 200
MAX_PAGES = 50


class InvoiceError(Exception):
    pass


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


def refresh(conn, client: CampfireClient, tenant_id: int, customer_id: int) -> int:
    """Copy the customer's contract-linked invoices and their payments. Returns the invoice count."""
    invoices = _pages(client, INVOICE_PATH, {"client": customer_id, "contract_linked": "true"}, "invoices:read")
    for inv in invoices:
        if inv.get("is_deleted"):
            conn.execute("DELETE FROM campfire_invoice WHERE id = %s", (int(inv["id"]),))
            continue
        number = inv.get("revenue_contract_number")
        name = inv.get("revenue_contract_name")
        label = " · ".join(str(x) for x in (number, name) if x) or None
        conn.execute("""
            INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, contract_label, invoice_number,
                invoice_date, due_date, total_amount, amount_paid, amount_due, status, paid_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET revenue_contract = EXCLUDED.revenue_contract,
                contract_label = EXCLUDED.contract_label, invoice_number = EXCLUDED.invoice_number,
                invoice_date = EXCLUDED.invoice_date, due_date = EXCLUDED.due_date,
                total_amount = EXCLUDED.total_amount, amount_paid = EXCLUDED.amount_paid,
                amount_due = EXCLUDED.amount_due, status = EXCLUDED.status, paid_date = EXCLUDED.paid_date,
                synced_at = now()
        """, (int(inv["id"]), tenant_id, customer_id, inv.get("revenue_contract"), label, inv.get("invoice_number"),
              inv.get("invoice_date"), inv.get("due_date"), _money(inv.get("total_amount")),
              _money(inv.get("amount_paid")), _money(inv.get("amount_due")), inv.get("status"),
              inv.get("paid_date")))
        if _money(inv.get("amount_paid")) or inv.get("paid_date"):
            for p in _pages(client, PAYMENT_PATH, {"invoice_id": int(inv["id"])}, "invoice_payments:read"):
                conn.execute("""
                    INSERT INTO campfire_invoice_payment (id, invoice_id, amount, payment_date, payment_type, voided_date)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET amount = EXCLUDED.amount, payment_date = EXCLUDED.payment_date,
                        payment_type = EXCLUDED.payment_type, voided_date = EXCLUDED.voided_date, synced_at = now()
                """, (int(p["id"]), int(inv["id"]), _money(p.get("amount")), p.get("payment_date"),
                      p.get("payment_type"), p.get("voided_date")))
    return len([i for i in invoices if not i.get("is_deleted")])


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
