"""A gift counts in its pools from the day its money is invested, not the day it arrives."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import allocations, staff
from app.main import app
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS iv_test CASCADE")
        c.execute("CREATE SCHEMA iv_test")
        c.execute("SET search_path TO iv_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA iv_test CASCADE")


@pytest.fixture
def web(conn, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Div_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        yield client


def one(conn, sql, *args):
    return staff.rows(conn, sql, args)[0]


def setup(conn, pool_name):
    """Fund 101 all in one pool, worth $10,000 at January 31, and a $1,000 check dated February 10."""
    pool = one(conn, "SELECT * FROM pool WHERE name = %s", pool_name)
    fund = one(conn, "SELECT * FROM fund WHERE number = '101'")
    allocations.set_fund_mix(conn, fund["id"], {pool["id"]: D("100")})
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    gift(conn, donor, fund, pool, date(2026, 1, 1), "10000", invested=date(2026, 1, 1))
    return pool, fund, donor


def gift(conn, donor, fund, pool, when, amount, method="check", invested=None):
    gid = conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, receipt_number) "
                       "VALUES (%s, %s, %s, %s, %s, 'R-' || %s) RETURNING id",
                       (donor, fund["id"], when, amount, method, str(when))).fetchone()[0]
    conn.execute("UPDATE gift SET donation_id = id WHERE id = %s", (gid,))
    allocations.set_gift_slices(conn, gid, D(amount), {pool["id"]: D("100")}, custom=False)
    if invested:
        invest(conn, gid, invested)
    return gid


def invest(conn, gid, when):
    conn.execute("INSERT INTO gift_transfer (donation_id, invested_on, status) VALUES (%s, %s, 'posted')", (gid, when))


def value(web, pool, end, mv):
    r = web.post(f"/pools/{pool['id']}/valuations", follow_redirects=False,
                 data={"period_end": end, "frequency": "monthly", "market_value": mv, "action": "save"})
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("?")[0].split("/")[-1])


def test_uninvested_gift_makes_no_false_loss(conn, web):
    pool, fund, donor = setup(conn, "Pool 1")
    value(web, pool, "2026-01-31", "10200")
    gid = gift(conn, donor, fund, pool, date(2026, 2, 10), "1000")
    value(web, pool, "2026-02-28", "10200")   # the statement doesn't have the $1,000
    feb = one(conn, "SELECT * FROM pool_valuation ORDER BY period_end DESC LIMIT 1")
    assert (feb["contributions"], feb["unrealized_gl"], feb["units_new"]) == (0, 0, 0)
    assert feb["unit_value"] == feb["unit_value_begin"] == D("10.20")

    # It is still the fund's money and the donor's gift.
    pos = allocations.positions(conn, fund["id"])[0]
    assert (pos["gifts_in"], pos["uninvested"], pos["pending"]) == (D("11000"), D("1000"), 0)
    last = allocations.value_history(conn, fund["id"])[-1]
    assert (last["closing_balance"], last["uninvested"], last["total_value"], last["gifts_to_date"]) == (
        D("10200"), D("1000"), D("11200"), D("11000"))
    assert "$1,000.00 waiting to be invested" in web.get(f"/funds/{fund['id']}").text
    assert "$1,000.00 is waiting to be invested in this pool" in web.get(f"/pools/{pool['id']}").text
    page = web.get(f"/donors/{donor}?rf_start=2026-01-01&rf_end=2026-02-28").text
    assert "$1,000.00</b> in gifts waiting to be invested" in page and "$11,000.00 given" in page

    # Once invested it buys in at the previous valuation, with no gain or loss from arriving.
    invest(conn, gid, date(2026, 3, 5))
    value(web, pool, "2026-03-31", "11200")
    mar = one(conn, "SELECT * FROM pool_valuation ORDER BY period_end DESC LIMIT 1")
    assert (mar["contributions"], mar["unrealized_gl"], mar["unit_value"]) == (D("1000"), 0, D("10.20"))
    assert mar["units_new"] == D("98.039216")
    assert "waiting to be invested in this pool" not in web.get(f"/pools/{pool['id']}").text
    page = web.get(f"/pools/{pool['id']}/valuations/{mar['id']}").text   # the donor holds all of the fund's shares
    assert "1,098.0392" in page


def test_average_daily_balance_counts_from_the_invested_date(conn, web):
    pool, fund, donor = setup(conn, "Pool 3")
    value(web, pool, "2026-01-31", "10000")
    gift(conn, donor, fund, pool, date(2026, 2, 10), "1000", invested=date(2026, 2, 15))
    vid = value(web, pool, "2026-02-28", "11100")
    trail = staff.adb_trail(conn, vid)[0]["stretches"]
    assert [(s["start_date"], s["balance"]) for s in trail] == [(date(2026, 2, 1), D("10000")), (date(2026, 2, 15), D("11000"))]
    page = web.get(f"/pools/{pool['id']}/valuations/{vid}").text
    assert "Ada" in page and "$11,100.00" in page


def test_stock_counts_from_its_gift_date(conn, web):
    pool, fund, donor = setup(conn, "Pool 1")
    gift(conn, donor, fund, pool, date(2026, 1, 20), "1000", method="stock")
    value(web, pool, "2026-01-31", "11000")
    assert one(conn, "SELECT * FROM pool_valuation")["contributions"] == D("11000")


def test_valuations_saved_before_this_rule_keep_their_gifts(conn, web):
    pool, fund, donor = setup(conn, "Pool 1")
    gid = gift(conn, donor, fund, pool, date(2026, 1, 20), "1000")
    later = gift(conn, donor, fund, pool, date(2026, 2, 3), "500")
    # As the database stood before: the January valuation counted the uninvested gift.
    conn.execute("UPDATE gift_pool SET counted_from_gift_date = TRUE WHERE gift_id = %s", (gid,))
    vid = value(web, pool, "2026-01-31", "11000")
    conn.execute("DROP VIEW gift_slice")
    conn.execute("ALTER TABLE gift_pool DROP COLUMN counted_from_gift_date")
    conn.execute(SCHEMA)
    conn.execute(SCHEMA)   # runs on every start
    entered = {r["gift_id"]: r["entered_on"] for r in staff.rows(conn, "SELECT gift_id, entered_on FROM gift_slice")}
    assert entered[gid] == date(2026, 1, 20) and entered[later] is None
    # Deleting that valuation puts the gift under the new rule.
    web.post(f"/pools/{pool['id']}/valuations/{vid}/delete")
    assert one(conn, "SELECT entered_on FROM gift_slice WHERE gift_id = %s", gid)["entered_on"] is None


def test_contribution_shows_the_day_it_is_sent_and_keeps_that_date(conn, web):
    """Dave, 2027-01-01: gift on the 10th, sent to the custodian on the 15th, valued at month end."""
    pool, fund, donor = setup(conn, "Pool 1")
    value(web, pool, "2026-01-31", "10200")
    gid = gift(conn, donor, fund, pool, date(2026, 2, 10), "1000")
    url = f"/pools/{pool['id']}"

    def feb():
        tx = staff.transactions(conn, pool_id=pool["id"])
        return [(t["kind"], t["date"].day, t["amount"]) for t in tx["all"]
                if t["date"] > date(2026, 1, 31) and t["kind"] != "Allocation"]

    gifted, sent = ("Donation", 10, D("1000")), ("Contribution", 15, D("1000"))
    assert feb() == [gifted]
    assert 'id="next-in"' not in web.get(url).text

    invest(conn, gid, date(2026, 2, 15))
    assert feb() == [sent, gifted]   # before any valuation
    page = web.get(url).text
    assert "$1,000.00 of contributions since the last valuation" in page and "Waiting for next valuation" in page
    assert "Waiting for next valuation" in web.get(f"/funds/{fund['id']}").text

    vid = value(web, pool, "2026-02-28", "11300")
    assert feb() == [sent, gifted]   # same date, and still only once
    page = web.get(url).text
    assert "Waiting for next valuation" not in page and 'id="next-in"' not in page
    val = one(conn, "SELECT * FROM pool_valuation WHERE id = %s", vid)
    assert (val["contributions"], val["unrealized_gl"]) == (D("1000"), D("100"))
    mine = [c for c in staff.transactions(conn, pool_id=pool["id"])["contributions"] if c["valuation_id"] == vid]
    assert sum(c["contributions"] for c in mine) == val["contributions"]
    assert abs(sum(c["units"] for c in mine) - val["units_new"]) < D("0.000001")

    # Deleting the valuation puts the contribution back to waiting, on the same date.
    assert web.post(f"{url}/valuations/{vid}/delete", follow_redirects=False).status_code == 303
    assert feb() == [sent, gifted] and "Waiting for next valuation" in web.get(url).text


def test_contributions_with_a_withdrawal_and_a_late_gift(conn, web):
    pool, fund, donor = setup(conn, "Pool 1")
    value(web, pool, "2026-01-31", "10000")
    did = conn.execute("INSERT INTO distribution (fund_id, amount, purpose, payee, requested_by, status, created_at) "
                       "VALUES (%s, 500, 'x', 'x', 'x', 'approved', '2026-02-12') RETURNING id", (fund["id"],)).fetchone()[0]
    allocations.set_distribution_slices(conn, did, D("500"), {pool["id"]: D("100")})
    vid = value(web, pool, "2026-02-28", "9500")
    gift(conn, donor, fund, pool, date(2026, 2, 20), "700", method="stock")   # recorded after February was valued
    tx = staff.transactions(conn, pool_id=pool["id"])
    out, = [c for c in tx["contributions"] if c["distributions"]]
    late, = [c for c in tx["contributions"] if c["left_out"]]
    assert (out["valuation_id"], out["distributions"], out["contributions"], out["units"]) == (vid, D("500"), 0, D("-50"))
    assert late["contributions"] == D("700") and late["units"] is None
    assert "Recorded after the 2026-02-28 valuation" in web.get(f"/pools/{pool['id']}").text


def test_two_contributions_in_a_month_pay_the_last_valuations_nav(conn, web):
    """Dave, 2027-01-01: the 15th and the 20th both buy at the end of the previous month's NAV, and it doesn't move."""
    pool, fund, donor = setup(conn, "Pool 1")   # 1,000 shares at $10
    value(web, pool, "2026-01-31", "12500")     # NAV $12.50
    url = f"/pools/{pool['id']}"

    def bought():
        return {c["date"].day: (c["unit_value_begin"], c["units"])
                for c in staff.transactions(conn, pool_id=pool["id"])["contributions"] if c["date"].month == 2}

    for day, amount in ((10, "1000"), (18, "2500")):
        gift(conn, donor, fund, pool, date(2026, 2, day), amount, invested=date(2026, 2, day + 2 if day == 18 else 15))
    want = {15: (D("12.5"), D("80")), 20: (D("12.5"), D("200"))}
    assert bought() == want
    page = web.get(url).text
    assert "$12.5000</div>" in page                     # NAV per share tile
    assert "1,280.0000" in page and "$16,000.00" in page   # current shares and value
    assert "at $12.5000 a share" in page
    pos, = allocations.positions(conn, fund["id"])
    assert (pos["units"], pos["pending"], pos["pending_units"]) == (D("1000"), D("3500"), D("280"))
    assert "280.0000 shares" in web.get(f"/funds/{fund['id']}").text

    vid = value(web, pool, "2026-02-28", "17600")
    val = one(conn, "SELECT * FROM pool_valuation WHERE id = %s", vid)
    assert (val["contributions"], val["units_new"], val["total_units"]) == (D("3500"), D("280"), D("1280"))
    assert (val["unit_value_begin"], val["unit_value"], val["unrealized_gl"]) == (D("12.5"), D("13.75"), D("1600"))
    assert bought() == want   # the valuation doesn't reprice them


def test_first_contribution_to_a_pool_starts_at_ten_dollars(conn, web):
    pool, fund, donor = setup(conn, "Pool 1")
    page = web.get(f"/pools/{pool['id']}").text
    assert "$10,000.00 contributed, not valued yet, at $10.0000 a share" in page and "1,000.0000" in page


def test_an_ownership_pool_shows_contributions_without_shares(conn, web):
    pool, fund, donor = setup(conn, "Pool 3")
    value(web, pool, "2026-01-31", "10000")
    gift(conn, donor, fund, pool, date(2026, 2, 10), "1000", invested=date(2026, 2, 15))
    c = staff.transactions(conn, pool_id=pool["id"])["contributions"][0]
    assert (c["date"].day, c["units"], c["valuation_id"]) == (15, None, None)
    page = web.get(f"/pools/{pool['id']}").text
    assert "$11,000.00" in page and "a share" not in page.split('id="ownership"')[1].split('id="history"')[0]
