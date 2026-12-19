"""Copy the connected workspace's vendors from Campfire, for the fund manager picker."""

from __future__ import annotations

from urllib.parse import urlsplit

from .campfire import CampfireClient

VENDOR_PATH = "/coa/api/vendor"
PAGE_SIZE = 200
MAX_PAGES = 50


class VendorSyncError(Exception):
    pass


def fetch_vendors(client: CampfireClient) -> list[dict]:
    """All vendors (not customers or employees), following Campfire's cursor pages."""
    out: list[dict] = []
    params: dict = {"vendor_type": "vendor", "limit": PAGE_SIZE, "cursor": "", "include_inactive": "true"}
    url = VENDOR_PATH
    for _ in range(MAX_PAGES):
        resp = client.get(url, params=params)
        if resp.status_code == 403:
            raise VendorSyncError("Campfire refused the vendor list. Reconnect the workspace so Lantern "
                                  "gets the vendors:read permission.")
        if resp.status_code != 200:
            raise VendorSyncError(f"Campfire returned {resp.status_code} for the vendor list.")
        body = resp.json()
        for v in body.get("results", []):
            if v.get("vendor_type", "vendor") != "vendor" or not v.get("name"):
                continue
            out.append({"id": int(v["id"]), "name": v["name"].strip(), "status": v.get("status")})
        nxt = body.get("next")
        if not nxt:
            return out
        # next is a full URL with its own query string
        parts = urlsplit(nxt)
        url, params = parts.path + (f"?{parts.query}" if parts.query else ""), None
    raise VendorSyncError("The vendor list has more pages than Lantern reads at once.")


def save_vendors(conn, tenant_id: int, vendors: list[dict]) -> int:
    conn.execute("DELETE FROM campfire_vendor WHERE tenant_id = %s", (tenant_id,))
    for v in vendors:
        conn.execute("""
            INSERT INTO campfire_vendor (id, tenant_id, name, status) VALUES (%s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, name = EXCLUDED.name,
                status = EXCLUDED.status, synced_at = now()
        """, (v["id"], tenant_id, v["name"], v["status"]))
    return len(vendors)
