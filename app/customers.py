"""Link Lantern donors to Campfire customers.

In Campfire a customer is a payee with vendor_type "customer": listed with
GET /coa/api/vendor?vendor_type=customer and created with POST /coa/api/vendor
(both need the app's vendors permission; creating needs vendors:write).
Lantern keeps the donor's other details itself; Campfire holds only the
customer record that pledges, invoices and journal lines point at.
"""

from __future__ import annotations

import re

from urllib.parse import urlsplit

from .campfire import CampfireClient

VENDOR_PATH = "/coa/api/vendor"
PAGE_SIZE = 200
MAX_PAGES = 50


class CustomerError(Exception):
    pass


def fetch_customers(client: CampfireClient) -> list[dict]:
    """Every customer in the workspace, following Campfire's cursor pages."""
    out: list[dict] = []
    params: dict | None = {"vendor_type": "customer", "limit": PAGE_SIZE, "cursor": "", "include_inactive": "true"}
    url = VENDOR_PATH
    for _ in range(MAX_PAGES):
        resp = client.get(url, params=params)
        if resp.status_code == 403:
            raise CustomerError("Campfire refused the customer list. Add the vendors:read permission to "
                                "the Lantern app in Campfire, promote it, then reconnect the workspace.")
        if resp.status_code != 200:
            raise CustomerError(f"Campfire returned {resp.status_code} for the customer list.")
        body = resp.json()
        for c in body.get("results", []):
            if c.get("vendor_type") != "customer" or not c.get("name"):
                continue
            out.append({"id": int(c["id"]), "name": c["name"].strip(), "email": c.get("email"),
                        "status": c.get("status")})
        nxt = body.get("next")
        if not nxt:
            return out
        parts = urlsplit(nxt)  # next is a full URL with its own query string
        url, params = parts.path + (f"?{parts.query}" if parts.query else ""), None
    raise CustomerError("The customer list has more pages than Lantern reads at once.")


def save_customers(conn, tenant_id: int, customers: list[dict]) -> int:
    conn.execute("DELETE FROM campfire_customer WHERE tenant_id = %s", (tenant_id,))
    for c in customers:
        conn.execute("""
            INSERT INTO campfire_customer (id, tenant_id, name, email, status) VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, name = EXCLUDED.name,
                email = EXCLUDED.email, status = EXCLUDED.status, synced_at = now()
        """, (c["id"], tenant_id, c["name"], c["email"], c["status"]))
    return len(customers)


CITY_STATE_ZIP = re.compile(r"^(.+?),?\s+([A-Za-z]{2})\.?\s+(\d{5}(?:-\d{4})?)$")


def customer_payload(donor: dict) -> dict:
    """The Campfire customer body for a donor: name, contact details and mailing address."""
    body: dict = {"vendor_type": "customer", "name": donor["name"].strip(), "status": "ACTIVE",
                  "external_id": f"lantern-donor-{donor['id']}"}
    if donor.get("kind") == "organization":
        body["company_name"] = body["name"]
    if donor.get("email"):
        body["email"] = donor["email"]
    if donor.get("phone"):
        body["phone_number"] = donor["phone"]
    lines = [ln.strip() for ln in (donor.get("address") or "").splitlines() if ln.strip()]
    if lines:
        body["billing_addressee"] = body["name"]
        # A last line like "Springfield, IL 62704" fills city, state and zip.
        found = CITY_STATE_ZIP.match(lines[-1]) if len(lines) > 1 else None
        if found:
            body["billing_city"], body["billing_state"], body["billing_zip_code"] = found.groups()
            lines = lines[:-1]
        body["billing_address_street_1"] = lines[0]
        if len(lines) > 1:
            body["billing_address_street_2"] = ", ".join(lines[1:])
    return body


def delete_customer(client: CampfireClient, customer_id: int, reason: str) -> None:
    """Delete a customer. Campfire does it in the background, so 202 is the usual answer."""
    resp = client.post(f"{VENDOR_PATH}/{customer_id}/delete", json={"reason": reason})
    if resp.status_code not in (200, 202, 204, 404):
        raise CustomerError(f"Campfire returned {resp.status_code} deleting customer {customer_id}: {resp.text[:200]}")


def create_customer(client: CampfireClient, donor: dict) -> dict:
    """Create the donor's customer in Campfire and return {id, name}."""
    if donor.get("demo"):
        raise CustomerError("Sample donors go to Campfire with the demo data: Pools, then Demo data in Campfire.")
    resp = client.post(VENDOR_PATH, json=customer_payload(donor))
    if resp.status_code == 403:
        raise CustomerError("Campfire refused to create the customer. Add the vendors:write permission to "
                            "the Lantern app in Campfire, promote it, then reconnect the workspace.")
    if resp.status_code not in (200, 201):
        detail = resp.text[:300]
        raise CustomerError(f"Campfire returned {resp.status_code} creating the customer: {detail}")
    body = resp.json()
    return {"id": int(body["id"]), "name": body.get("name") or donor["name"], "email": body.get("email"),
            "status": body.get("status")}


def update_customer(client: CampfireClient, customer_id: int, donor: dict) -> dict:
    """Send the donor's current name, contact details and address to their Campfire customer.
    external_id and status are left as they are."""
    body = {k: v for k, v in customer_payload(donor).items() if k not in ("external_id", "status", "vendor_type")}
    # A cleared field should clear in Campfire too.
    for key in ("email", "phone_number", "billing_addressee", "billing_address_street_1", "billing_address_street_2",
                "billing_city", "billing_state", "billing_zip_code"):
        body.setdefault(key, None)
    if donor.get("kind") != "organization":
        body.setdefault("company_name", None)
    resp = client.patch(f"{VENDOR_PATH}/{customer_id}", json=body)
    if resp.status_code == 403:
        raise CustomerError("Campfire refused to update the customer. The Lantern app needs vendors:write.")
    if resp.status_code not in (200, 201):
        raise CustomerError(f"Campfire returned {resp.status_code} updating the customer: {resp.text[:300]}")
    out = resp.json()
    return {"id": customer_id, "name": out.get("name") or donor["name"], "email": out.get("email"),
            "status": out.get("status")}


def remember(conn, tenant_id: int, customer: dict) -> None:
    """Add one customer to the local list (after creating it) without a full refresh."""
    conn.execute("""
        INSERT INTO campfire_customer (id, tenant_id, name, email, status) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, email = EXCLUDED.email, synced_at = now()
    """, (customer["id"], tenant_id, customer["name"], customer.get("email"), customer.get("status")))


def linked_elsewhere(conn, customer_id: int, donor_id: int | None) -> str | None:
    """The name of another donor already linked to this customer, if any."""
    row = conn.execute("SELECT name FROM donor WHERE campfire_customer_id = %s AND id IS DISTINCT FROM %s",
                       (customer_id, donor_id)).fetchone()
    return row[0] if row else None
