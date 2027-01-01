"""Pool 1's demo data in Campfire: an opening balance at 12/31/2023, then monthly entries.

Dave, 2027-01-01: combine the real gifts with the demo data, and push the demo data into
Campfire too, from 2024, gifts by donor, with a dummy customer for each demo donor.
Once it's there, Campfire's investments for Pool 1 equal Lantern's, real money included, so
Pool 1's own later valuations can post in full.

The entries are journals.build_entries() for the demo valuations, recorded in valuation_journal.
There are a couple of hundred, so each request works for BUDGET seconds and the page carries on
with the next one. Any of it can be taken out again with remove().
"""

from __future__ import annotations

import time
from decimal import Decimal

import httpx

from . import customers, journals
from .campfire import CampfireClient

BUDGET = 20  # seconds of posting per request
SETTLE = "2 minutes"  # an unanswered entry this old is no longer on its way, so Campfire can be asked about it
REASON = "Lantern demo data removed"
SUFFIX = " (Demo)"  # how the dummy customers are told apart from real ones in Campfire


def _rows(conn, sql, params=()):
    from .staff import rows  # staff imports this module

    return rows(conn, sql, params)


def months(conn) -> list[dict]:
    """The opening balance and each demo month after it, oldest first, with its entries."""
    out = _rows(conn, "SELECT * FROM pool_valuation WHERE demo AND period_end >= %s ORDER BY period_end",
                (journals.DEMO_OPENING,))
    for v in out:
        v["entries"] = journals.build_entries(conn, v["id"])
        v["opening"] = v["period_end"] == journals.DEMO_OPENING
        v["posted"] = sum(e.status == "posted" for e in v["entries"])
    return out


def summary(found: list[dict]) -> dict:
    entries = [e for v in found for e in v["entries"]]
    # What the entries leave in Investments, to hold against Lantern's own value.
    balance = sum((l.debit - l.credit for e in entries for l in e.lines if l.role == "investments"), Decimal(0))
    return {"total": len(entries), "posted": sum(e.status == "posted" for e in entries),
            "sent": sum(e.status is not None for e in entries), "balance": balance}


def waiting(conn, pool_id: int) -> str | None:
    """Why this pool's own valuation can't post yet: it builds on demo money Campfire doesn't have."""
    demo = [v for v in months(conn) if v["pool_id"] == pool_id]
    if any(e.status != "posted" for v in demo for e in v["entries"]):
        return ("This pool's results are partly earned by demo money that isn't in Campfire yet. "
                "Post the demo data first: Pools, then Demo data in Campfire.")
    return None


def settle(conn, client: CampfireClient) -> str | None:
    """Ask Campfire about entries it never answered for. Returns what to tell staff if any are still open."""
    for s in _rows(conn, f"""
        SELECT j.valuation_id, j.process, coalesce(g.gift_date, v.period_end) AS day, j.posted_at < now() - interval '{SETTLE}' AS old
        FROM valuation_journal j JOIN pool_valuation v ON v.id = j.valuation_id
        LEFT JOIN gift g ON j.process = 'gift-' || g.id WHERE v.demo AND j.status <> 'posted'
    """):
        if not s["old"]:
            return "Campfire hasn't answered for an entry yet. Wait two minutes, then continue, and Lantern will look for it."
        day, ref = s["day"].isoformat(), journals.ref_number(s["valuation_id"], s["process"])
        resp = client.get(journals.JE_PATH, params={"start_date": day, "end_date": day, "limit": 500})
        if resp.status_code != 200:
            return f"Campfire returned {resp.status_code} when Lantern looked for {ref}: {resp.text[:200]}"
        body = resp.json()
        hit = next((r for r in body["results"] if r.get("ref_number") == ref), None)
        if hit:
            conn.execute("UPDATE valuation_journal SET status = 'posted', campfire_je_id = %s "
                         "WHERE valuation_id = %s AND process = %s", (hit["id"], s["valuation_id"], s["process"]))
        elif body.get("next"):
            return f"Look for {ref} in Campfire on {day}: there are too many entries that day for Lantern to check."
        else:
            conn.execute("DELETE FROM valuation_journal WHERE valuation_id = %s AND process = %s",
                         (s["valuation_id"], s["process"]))
        conn.commit()
    return None


def make_customers(conn, client: CampfireClient, tenant_id: int) -> None:
    """A dummy Campfire customer for each demo donor without one. One left by an earlier try is used again."""
    missing = _rows(conn, "SELECT * FROM donor WHERE demo AND campfire_customer_id IS NULL ORDER BY id")
    there = {c["name"]: c for c in customers.fetch_customers(client)} if missing else {}
    for d in missing:
        name = d["name"] + SUFFIX
        c = there.get(name) or customers.create_customer(client, {"id": d["id"], "kind": d["kind"], "name": name})
        customers.remember(conn, tenant_id, c)
        conn.execute("UPDATE donor SET campfire_customer_id = %s WHERE id = %s", (c["id"], d["id"]))
        conn.commit()


def drop_customers(conn, client: CampfireClient) -> None:
    """Delete the dummy customers this page made, once their entries are gone."""
    for d in _rows(conn, """
        SELECT d.id, c.id AS customer FROM donor d JOIN campfire_customer c ON c.id = d.campfire_customer_id
        WHERE d.demo AND c.name LIKE %s ORDER BY d.id
    """, ("%" + SUFFIX,)):
        customers.delete_customer(client, d["customer"], REASON)
        conn.execute("UPDATE donor SET campfire_customer_id = NULL WHERE id = %s", (d["id"],))
        conn.execute("DELETE FROM campfire_customer WHERE id = %s", (d["customer"],))
        conn.commit()


def post(conn, client: CampfireClient, accounts: list[dict], tenant_id: int, entity_id: int, budget: float = BUDGET) -> tuple[str | None, bool]:
    """Post what isn't there yet, oldest first. Returns (problem, whether there is more to do)."""
    if problem := settle(conn, client):
        return problem, True
    # Every account has to exist before anything, customers included, is created.
    journals.resolve_accounts(accounts, [e for v in months(conn) for e in v["entries"]])
    make_customers(conn, client, tenant_id)
    found = months(conn)
    ids = journals.resolve_accounts(accounts, [e for v in found for e in v["entries"]])
    until = time.monotonic() + budget
    for v in found:
        for e in v["entries"]:
            if e.status is not None:
                continue
            if time.monotonic() > until:
                return None, True
            journals.post_one(conn, client, e, v["id"], ids, entity_id)
            if e.status != "posted":
                return f"{e.memo}: {e.error or 'already being posted in another window.'}", True
    return None, False


def remove(conn, client: CampfireClient, budget: float = BUDGET) -> tuple[str | None, bool]:
    """Delete the demo entries from Campfire, newest first. Returns (problem, whether there is more to do)."""
    if problem := settle(conn, client):
        return problem, True
    until = time.monotonic() + budget
    for j in _rows(conn, """
        SELECT j.*, v.period_end FROM valuation_journal j JOIN pool_valuation v ON v.id = j.valuation_id
        WHERE v.demo ORDER BY v.period_end DESC, j.process
    """):
        if time.monotonic() > until:
            return None, True
        what = f"{journals.ref_number(j['valuation_id'], j['process'])} ({j['period_end']})"
        try:
            resp = client.post(f"{journals.JE_PATH}/{j['campfire_je_id']}/delete", json={"reason": REASON})
        except httpx.TransportError:  # deleting again is safe: one that's gone answers 404
            return f"Campfire didn't answer when deleting {what}. Try again.", True
        if resp.status_code == 202:
            return f"Campfire needs someone to approve deleting {what}. Approve it there, then continue.", True
        if resp.status_code not in (200, 204, 404):
            return f"Campfire wouldn't delete {what}: {resp.status_code} {resp.text[:200]}", True
        conn.execute("DELETE FROM valuation_journal WHERE valuation_id = %s AND process = %s",
                     (j["valuation_id"], j["process"]))
        conn.commit()
    drop_customers(conn, client)
    return None, False
