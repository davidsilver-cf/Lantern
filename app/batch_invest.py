"""Ready to invest: every gift and pledge payment waiting to go into the pools, posted together.

Dave (2027-01-01): staff wire several gifts to the custodian at once, so they shouldn't have to open
each receipt. Each donation still gets its own entry (gift_journals.post_transfer), so it traces to
its donor and can't be posted twice; only the clicking is shared.

Everything that can be checked is checked before the first entry goes out, and one problem stops
them all, so the entries match the wire. After that an entry Campfire refuses doesn't stop the
rest, but losing Campfire does: the ones left are still waiting and can be posted again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from . import gift_journals, pledge_differences, pledge_payments
from .campfire import CampfireClient
from .journals import JournalError, resolve_accounts
from .oauth import OAuthError

MOST = 50  # about a second each, and the page has to answer before the browser gives up


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


@dataclass
class Outcome:
    posted: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    started: bool = False  # False: nothing was sent to Campfire


def waiting(conn) -> list[dict]:
    """Each cash donation whose investment entry isn't posted, oldest first. "blocked" says why one can't be yet."""
    out = []
    for d in _rows(conn, """
            SELECT coalesce(g.donation_id, g.id) AS id, min(j.status) AS journal, min(t.status) AS transfer
            FROM gift g LEFT JOIN gift_journal j ON j.donation_id = coalesce(g.donation_id, g.id)
            LEFT JOIN gift_transfer t ON t.donation_id = coalesce(g.donation_id, g.id)
            WHERE g.method <> 'stock' AND NOT g.demo AND t.status IS DISTINCT FROM 'posted'
            GROUP BY 1 ORDER BY min(g.gift_date), 1"""):
        gifts = gift_journals.donation_rows(conn, d["id"])
        lead = gifts[0]
        blocked = gift_journals.transfer_blocker(conn, gifts, SimpleNamespace(status=d["journal"]))
        if d["transfer"]:
            blocked = "Posting started. Check Campfire, then finish it on the receipt."
        out.append({
            "id": d["id"], "gift_date": lead["gift_date"], "donor_id": lead["donor_id"], "donor": lead["donor"],
            "receipt_number": lead["receipt_number"], "pledge_id": lead["pledge_id"], "blocked": blocked,
            "amount": sum((g["amount"] for g in gifts), Decimal(0)),
            "lines": [{"fund_id": g["fund_id"], "fund": g["fund"], "amount": g["amount"]} for g in gifts],
            "pools": _rows(conn, """SELECT p.id, p.name, sum(gp.amount) AS amount
                                    FROM gift_pool gp JOIN gift g ON g.id = gp.gift_id JOIN pool p ON p.id = gp.pool_id
                                    WHERE coalesce(g.donation_id, g.id) = %s GROUP BY p.id, p.name ORDER BY p.name""", (d["id"],)),
            "differs": pledge_differences.for_payment(conn, d["id"]) if lead["pledge_id"] else [],
            "valued": pledge_payments.valued_pools(conn, d["id"], lead["gift_date"]),
        })
    return out


def post_all(conn, client: CampfireClient, donation_ids: list[int], campfire_accounts: list[dict], entity_id: int,
             invested_on: date) -> Outcome:
    """Post each donation's investment entry with the same invested date."""
    done = Outcome()
    found = {w["id"]: w for w in waiting(conn)}
    ids = list(dict.fromkeys(donation_ids))
    for i in ids:
        if i not in found:
            done.problems.append("One of the gifts you ticked is no longer waiting. Check the list and try again.")
            continue
        w = found[i]
        why = w["blocked"] or gift_journals.date_blocker(conn, i, w["gift_date"], invested_on)
        if not why:
            try:
                resolve_accounts(campfire_accounts, [gift_journals.build_transfer(conn, i, invested_on)])
            except JournalError as exc:
                why = str(exc)
        if why:
            done.problems.append(f"{w['donor']}, {w['receipt_number']}: {why}")
    if done.problems:
        return done
    done.started = True
    for n, i in enumerate(ids):
        who = f"{found[i]['donor']}, {found[i]['receipt_number']}"
        try:
            e = gift_journals.post_transfer(conn, client, i, campfire_accounts, entity_id, invested_on)
            conn.commit()  # what's in Campfire stays recorded whatever happens to the next one
        except gift_journals.NotPostable as exc:
            done.problems.append(f"{who}: {exc}")
            continue
        except (JournalError, OAuthError) as exc:
            conn.commit()
            left = len(ids) - n - 1
            done.problems.append(f"{who}: {exc}" + (f" Lantern stopped there, so {left} more {'was' if left == 1 else 'were'} not sent." if left else ""))
            break
        if e.status == "posted":
            done.posted.append(i)
        else:
            done.problems.append(f"{who}: {e.error or 'already being posted. Check Campfire.'}")
    return done
