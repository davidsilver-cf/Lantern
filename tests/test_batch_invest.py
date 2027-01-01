"""Ready to invest: several gifts and pledge payments moved into the pools together (Dave, 2027-01-01)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import httpx
import pytest

from app import allocations, batch_invest, main, staff
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_payments import campfire, payment, pledge  # noqa: F401

pytestmark = needs_db
ACCOUNTS = [{"id": i, "number": n, "status": "ACTIVE"} for i, n in
            ((10, "10100"), (11, "10500"), (12, "12100"), (14, "14000"), (15, "14300"))]
DAY = date(2026, 12, 31)


def check(conn, name, amount="1000", day=date(2026, 12, 5), journal="posted", customer=555):
    """A check for fund 102, all in its default pool."""
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES (%s, %s) RETURNING id", (name, customer)).fetchone()[0]
    fund = conn.execute("SELECT id FROM fund WHERE number = '102'").fetchone()[0]
    gid = staff.save_donation(conn, donor_id=donor, lines=[(fund, D(amount))], pledge_id=None, when=day, method="check",
                              reference=None, classes={fund: "permanent"}, restriction_note=None,
                              mixes={fund: allocations.all_mixes(conn)[fund]}, custom=False)
    if journal:
        conn.execute("INSERT INTO gift_journal (donation_id, status) VALUES (%s, %s)", (gid, journal))
    return gid


@pytest.fixture
def ready(pledge, monkeypatch):  # noqa: F811
    """Dave's recorded pledge payment and two checks, all ready, with Campfire connected to a stand-in."""
    conn, web, pid, *_ = pledge
    payment(conn)
    web.post(f"/pledges/{pid}/payments/71")
    paid = conn.execute("SELECT min(donation_id) FROM gift").fetchone()[0]
    ids = [paid, check(conn, "Ada"), check(conn, "Bo", "2500")]
    monkeypatch.setattr(staff, "connected_tenant_entity", lambda c: (46933, 66745))
    monkeypatch.setattr(staff.coa, "fetch_all", lambda c: ACCOUNTS)

    def answer(reply=None):
        posted, client = campfire(reply)
        monkeypatch.setattr(main, "campfire_client", lambda tenant: client)
        return posted
    return conn, web, ids, answer


def statuses(conn):
    return dict(conn.execute("SELECT donation_id, status FROM gift_transfer").fetchall())


def test_posts_the_ticked_ones_together_one_entry_each(ready):
    conn, web, (paid, ada, bo), answer = ready
    posted = answer()
    page = web.get("/invest").text
    assert all(x in page for x in ("Silver", "Ada", "Bo", "$16,000.00", "Pledge payment"))
    r = web.post("/invest", data={"donation": [paid, bo], "invested_on": "2026-12-31"})
    assert r.status_code == 303 and r.headers["location"] == f"/invest?posted={paid},{bo}"
    assert [p["ref_number"] for p in posted] == [f"LGI{paid}", f"LGI{bo}"] and {p["date"] for p in posted} == {"2026-12-31"}
    for p in posted:
        assert sum(D(l.get("debit_amount_native", 0)) for l in p["transactions"]) == \
               sum(D(l.get("credit_amount_native", 0)) for l in p["transactions"])
    after = web.get(r.headers["location"]).text
    assert "Posted 2 entries to Campfire, $15,000.00" in after
    assert [w["id"] for w in batch_invest.waiting(conn)] == [ada]
    # Sending the same form again posts nothing.
    again = web.post("/invest", data={"donation": [paid, bo], "invested_on": "2026-12-31"})
    assert again.status_code == 400 and "no longer waiting" in again.text and len(posted) == 2


def test_one_problem_stops_them_all_before_anything_is_sent(ready):
    conn, web, (paid, ada, bo), answer = ready
    posted = answer()
    late = check(conn, "Cy", day=date(2027, 1, 4))
    r = web.post("/invest", data={"donation": [ada, late], "invested_on": "2026-12-31"})
    assert r.status_code == 400 and "Nothing was posted" in r.text and "before the gift date" in r.text
    assert f'value="{ada}" aria-label="Ada, ' in r.text and r.text.count(" checked") == 2  # the ticks are kept
    pool = conn.execute("SELECT pool_id FROM gift_pool WHERE gift_id = %s", (ada,)).fetchone()[0]
    conn.execute("INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value, contributions, distributions, net_flows, unrealized_gl, gain) "
                 "VALUES (%s, '2026-12-31', 'monthly', 1, 0, 0, 0, 0, 0, 0)", (pool,))
    r = web.post("/invest", data={"donation": [ada], "invested_on": "2026-12-31"})
    assert r.status_code == 400 and "already valued through 2026-12-31" in r.text
    for data, why in (({"invested_on": "2026-12-31"}, "Tick at least one"), ({"donation": [ada], "invested_on": ""}, "Enter the date")):
        assert why in web.post("/invest", data=data).text
    assert posted == [] and statuses(conn) == {}


def test_a_refusal_skips_one_and_a_lost_connection_stops(ready):
    conn, web, (paid, ada, bo), answer = ready
    answer(httpx.Response(400, text="Period is closed"))
    r = web.post("/invest", data={"donation": [ada, bo], "invested_on": "2026-12-31"})
    assert r.status_code == 200 and r.text.count("Period is closed") == 2 and statuses(conn) == {}
    answer(httpx.ReadTimeout("slow"))
    r = web.post("/invest", data={"donation": [ada, bo, paid], "invested_on": "2026-12-31"})
    assert "may or may not be there" in r.text and "2 more were not sent" in r.text
    assert statuses(conn) == {ada: "posting"}  # held, so it can't be posted twice
    blocked = {w["id"]: w["blocked"] for w in batch_invest.waiting(conn)}
    assert "Check Campfire" in blocked[ada] and blocked[bo] is None and blocked[paid] is None


def test_what_is_not_ready_says_why(ready):
    conn, web, ids, answer = ready
    unposted, unlinked = check(conn, "Di", journal=None), check(conn, "Ed", customer=None)
    conn.execute("UPDATE gift SET demo = TRUE WHERE id = %s", (ids[1],))
    conn.execute("UPDATE gift SET method = 'stock', stock_symbol = 'A', stock_shares = 1 WHERE id = %s", (ids[2],))
    blocked = {w["id"]: w["blocked"] for w in batch_invest.waiting(conn)}
    assert set(blocked) == {ids[0], unposted, unlinked}  # not the sample or the stock gift
    assert "journal first" in blocked[unposted] and "Link the donor" in blocked[unlinked]
    page = web.get("/invest").text
    assert "Not ready yet" in page and "Post the gift&#39;s journal first." in page
