"""Create Lantern's GL accounts in the connected Campfire workspace.

Reads the workspace's chart of accounts (GET /coa/api/account), links each
Lantern account whose number already exists there, and creates the rest
(POST /coa/api/account). Needs the accounts:write permission, which also
covers reading. Never changes or deletes an existing Campfire account.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from .campfire import CampfireClient

ACCOUNT_PATH = "/coa/api/account"
PAGE_SIZE = 200
MAX_PAGES = 50

# role -> (account_type, account_subtype, cash flow classification), Campfire's enums.
CAMPFIRE_TYPES = {
    "cash": ("ASSET", "BANK", "NONE"),
    "suspense": ("ASSET", "OTHER_CURRENT_ASSET", "OPERATING"),
    "pledge_receipts": ("ASSET", "OTHER_CURRENT_ASSET", "OPERATING"),
    "pledges_receivable": ("ASSET", "OTHER_CURRENT_ASSET", "OPERATING"),
    "pledge_discount": ("ASSET", "OTHER_CURRENT_ASSET", "OPERATING"),
    "investments": ("ASSET", "OTHER_ASSET", "INVESTING"),
    "daf_payable": ("LIABILITY", "OTHER_CURRENT_LIABILITY", "OPERATING"),
    "na_without": ("EQUITY", "EQUITY", "NONE"),
    "na_temporary": ("EQUITY", "EQUITY", "NONE"),
    "na_perpetual": ("EQUITY", "EQUITY", "NONE"),
    "contributions": ("REVENUE", "INCOME", "NONE"),
    "releases": ("REVENUE", "INCOME", "NONE"),
    "investment_income": ("REVENUE", "INCOME", "NONE"),
    "realized_gl": ("OTHER_EXPENSE", "REALIZED_GAIN_LOSS", "NONE"),
    "unrealized_gl": ("OTHER_EXPENSE", "UNREALIZED_GAIN_LOSS", "NONE"),
    "mgmt_fees": ("OPERATING_EXPENSES", "EXPENSE", "NONE"),
    "other_fees": ("OPERATING_EXPENSES", "EXPENSE", "NONE"),
    "distributions": ("OPERATING_EXPENSES", "EXPENSE", "NONE"),
}
# DAFs come later; their account isn't created until then.
SKIP_ROLES = {"daf_payable"}


class CoaError(Exception):
    pass


@dataclass
class Outcome:
    number: str
    name: str
    used_for: str
    action: str  # "created", "exists", "failed", "skipped"
    detail: str = ""
    campfire_id: int | None = None


def fetch_accounts(client: CampfireClient) -> dict[str, dict]:
    """Campfire's accounts keyed by number (accounts without a number are left out)."""
    return {str(a["number"]): a for a in fetch_all(client) if a.get("number")}


def fetch_all(client: CampfireClient) -> list[dict]:
    """Every account in the workspace's chart of accounts that isn't deleted."""
    out: list[dict] = []
    url, params = ACCOUNT_PATH, {"limit": PAGE_SIZE, "offset": 0, "include_inactive": "true"}
    for _ in range(MAX_PAGES):
        resp = client.get(url, params=params)
        if resp.status_code == 403:
            raise CoaError("Campfire refused to list accounts. Lantern needs the Accounts write permission: "
                           "add it to the Lantern app in Campfire, then log in with Campfire again.")
        if resp.status_code != 200:
            raise CoaError(f"Campfire returned {resp.status_code} for the chart of accounts.")
        body = resp.json()
        results = body.get("results", body if isinstance(body, list) else [])
        out.extend(a for a in results if not a.get("is_deleted"))
        nxt = body.get("next") if isinstance(body, dict) else None
        if not nxt:
            return out
        parts = urlsplit(nxt)
        url, params = parts.path + (f"?{parts.query}" if parts.query else ""), None
    raise CoaError("The chart of accounts has more pages than Lantern reads at once.")


def planned(conn) -> list[dict]:
    """Lantern's accounts: each role's default, then pool overrides with their own number."""
    from .staff import rows  # staff imports this module

    roles = rows(conn, "SELECT role, number, name, label, description FROM account_role ORDER BY sort")
    out, seen = [], set()
    for r in roles:
        if r["role"] in SKIP_ROLES:
            continue
        out.append({"role": r["role"], "number": r["number"] or "", "name": r["name"] or "",
                    "used_for": r["label"], "description": r["description"], "pool_id": None})
        if r["number"]:
            seen.add(r["number"])
    for r in rows(conn, """
        SELECT pa.pool_id, pa.role, pa.number, pa.name, ar.label, ar.description, p.name AS pool
        FROM pool_account pa JOIN account_role ar ON ar.role = pa.role JOIN pool p ON p.id = pa.pool_id
        ORDER BY pa.number"""):
        if r["number"] in seen:
            continue
        seen.add(r["number"])
        out.append({"role": r["role"], "number": r["number"], "name": r["name"],
                    "used_for": f'{r["label"]} for {r["pool"]}', "description": r["description"],
                    "pool_id": r["pool_id"]})
    return out


def push(conn, client: CampfireClient) -> list[Outcome]:
    existing = fetch_accounts(client)
    results: list[Outcome] = []
    for a in planned(conn):
        o = Outcome(a["number"], a["name"], a["used_for"], "skipped")
        if not a["number"]:
            o.detail = "No number in Lantern. Campfire's own account is used; map it by number when it has one."
            results.append(o)
            continue
        hit = existing.get(a["number"])
        if hit:
            o.action, o.campfire_id = "exists", int(hit["id"])
            o.detail = f'Already in Campfire as "{hit.get("name", "")}"'
        else:
            acct_type, subtype, cashflow = CAMPFIRE_TYPES[a["role"]]
            resp = client.post(ACCOUNT_PATH, json={
                "number": a["number"], "name": a["name"], "description": a["description"],
                "account_type": acct_type, "account_subtype": subtype,
                "account_cashflow_classification": cashflow, "status": "ACTIVE",
                "include_in_eliminations": False, "include_in_revaluations": False,
            })
            if resp.status_code in (200, 201):
                o.action, o.campfire_id = "created", int(resp.json()["id"])
            elif resp.status_code == 403:
                o.action = "failed"
                o.detail = ("Campfire refused. Add the Accounts write permission to the Lantern app, "
                            "then log in with Campfire again.")
            else:
                o.action, o.detail = "failed", f"Campfire returned {resp.status_code}: {resp.text[:200]}"
        if o.campfire_id is not None:
            if a["pool_id"] is None:
                conn.execute("UPDATE account_role SET campfire_account_id = %s WHERE role = %s",
                             (o.campfire_id, a["role"]))
        results.append(o)
    return results
