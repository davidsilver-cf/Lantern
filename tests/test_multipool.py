"""Funds in several pools: default mix, per-gift allocation, per-pool valuations and fund totals."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import allocations, posting, staff
from app.seed import seed

from .invested import invest_gifts

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()
D = Decimal


def test_split_keeps_every_cent():
    out = allocations.split(D("100.00"), {1: D("33.3333"), 2: D("33.3333"), 3: D("33.3334")})
    assert sum(out.values()) == D("100.00")
    assert out == {1: D("33.33"), 2: D("33.33"), 3: D("33.34")}
    assert allocations.split(D("1000"), {7: D("100")}) == {7: D("1000")}


@pytest.mark.parametrize("form, msg", [
    ({"pct_1": "60", "pct_2": "30"}, "add up to 90%"),
    ({"pct_1": "abc"}, "must be a number"),
    ({"pct_1": "120"}, "between 0 and 100"),
    ({"pct_1": "", "pct_2": "0"}, "at least one pool"),
])
def test_parse_mix_errors(form, msg):
    with pytest.raises(ValueError, match=msg):
        allocations.parse_mix(form, [1, 2, 3])


def test_parse_mix():
    assert allocations.parse_mix({"pct_1": "60%", "pct_3": " 40 ", "pct_2": ""}, [1, 2, 3]) == {1: D("60"), 3: D("40")}


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS mp_test CASCADE")
        c.execute("CREATE SCHEMA mp_test")
        c.execute("SET search_path TO mp_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA mp_test CASCADE")


def pools(conn):
    return {p["name"]: p for p in staff.rows(conn, "SELECT * FROM pool")}


def save_valuation(conn, pool, end, mv):
    result, _ = staff.compute_valuation(conn, pool, end, D(mv), frequency="quarterly")
    vid = conn.execute("""
        INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value, contributions,
            distributions, net_flows, income, realized_gl, unrealized_gl, management_fee, other_fees, gain,
            units_begin, units_new, total_units, unit_value_begin, unit_value)
        VALUES (%s, %s, 'quarterly', %s, %s, %s, %s, %s, 0, 0, %s, 0, 0, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (pool["id"], end, D(mv), result.opening_value, result.contributions, result.distributions,
          result.net_flows, result.unrealized, result.gain, result.units_begin, result.units_new,
          result.total_units, result.unit_value_open, result.unit_value_close)).fetchone()[0]
    for a in result.allocations:
        conn.execute("""
            INSERT INTO pool_allocation (valuation_id, fund_id, opening_balance, contributions, distributions,
                unrealized_gl, management_fee, other_fees, units_begin, units_new, units, ownership, gain,
                closing_balance)
            VALUES (%s, %s, %s, %s, %s, %s, 0, 0, %s, %s, %s, %s, %s, %s)
        """, (vid, a.fund_id, a.opening_balance, a.contributions, a.distributions, a.unrealized, a.units_begin,
              a.units_new, a.units, a.ownership, a.gain, a.closing_balance))
    return result


@needs_db
def test_existing_funds_and_gifts_get_a_default_mix(conn):
    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    mix = allocations.fund_mix(conn, fund["id"])
    assert [(m["pool_id"], m["pct"]) for m in mix] == [(fund["pool_id"], D("100"))]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    gid = conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method) "
                       "VALUES (%s, %s, '2026-01-10', 500, 'check') RETURNING id", (donor, fund["id"])).fetchone()[0]
    allocations.ensure_defaults(conn)
    allocations.ensure_defaults(conn)  # safe to run again
    slices = staff.rows(conn, "SELECT pool_id, amount FROM gift_pool WHERE gift_id = %s", (gid,))
    assert slices == [{"pool_id": fund["pool_id"], "amount": D("500.00")}]


@needs_db
def test_fund_in_two_pools_with_a_special_gift(conn):
    p = pools(conn)
    p1, p2, p3 = p["Pool 1"], p["Pool 2"], p["Pool 3"]
    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    allocations.set_fund_mix(conn, fund["id"], {p1["id"]: D("60"), p3["id"]: D("40")})
    assert staff.one(conn, "SELECT pool_id FROM fund WHERE id = %s", (fund["id"],))["pool_id"] == p1["id"]
    ada = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    bo = conn.execute("INSERT INTO donor (name) VALUES ('Bo') RETURNING id").fetchone()[0]

    def gift(donor, when, amount, mix=None):
        gid = conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method) "
                           "VALUES (%s, %s, %s, %s, 'check') RETURNING id",
                           (donor, fund["id"], when, amount)).fetchone()[0]
        allocations.set_gift_slices(conn, gid, D(amount), mix or allocations.all_mixes(conn)[fund["id"]],
                                    custom=mix is not None)
        invest_gifts(conn)
        return gid

    gift(ada, date(2026, 1, 15), "10000")                       # 6,000 to Pool 1, 4,000 to Pool 3
    special = gift(bo, date(2026, 2, 1), "5000", {p2["id"]: D("100")})  # all to Pool 2
    assert staff.one(conn, "SELECT custom_allocation FROM gift WHERE id = %s", (special,))["custom_allocation"]

    r1 = save_valuation(conn, p1, date(2026, 3, 31), "6600")
    r2 = save_valuation(conn, p2, date(2026, 3, 31), "5000")
    r3 = save_valuation(conn, p3, date(2026, 3, 31), "4200")
    assert r1.contributions == D("6000") and r2.contributions == D("5000") and r3.contributions == D("4000")
    assert r1.units_new == D("600")   # 6,000 at the first $10.00 NAV

    pos = {x["pool"]: x for x in allocations.positions(conn, fund["id"])}
    assert set(pos) == {"Pool 1", "Pool 2", "Pool 3"}
    assert pos["Pool 1"]["target"] == D("60") and pos["Pool 2"]["target"] is None
    assert pos["Pool 1"]["closing_balance"] == D("6600") and pos["Pool 1"]["units"] == D("600")
    assert pos["Pool 3"]["closing_balance"] == D("4200")
    assert sum(x["actual"] for x in pos.values()) == D("100")

    hist = allocations.value_history(conn, fund["id"])
    assert len(hist) == 1 and hist[0]["closing_balance"] == D("15800") and hist[0]["contributions"] == D("15000")
    assert hist[0]["gifts_to_date"] == D("15000")

    # A monthly valuation in only one pool still counts the other pools' last values.
    gift(ada, date(2026, 4, 10), "1000")
    save_valuation(conn, p3, date(2026, 4, 30), "4700")
    hist = allocations.value_history(conn, fund["id"])
    assert hist[-1]["closing_balance"] == D("6600") + D("5000") + D("4700")
    pos = {x["pool"]: x for x in allocations.positions(conn, fund["id"])}
    assert pos["Pool 1"]["pending"] == D("600.00")   # waits for Pool 1's next valuation

    # Journal lines carry the pool they're about.
    tags = posting.line_tags(conn, fund["id"], p3["id"])
    assert p3["campfire_tag_id"] in tags and p1["campfire_tag_id"] not in tags


@needs_db
def test_fund_and_gift_pages(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    p = pools(conn)
    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dmp_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    base = {"name": fund["name"], "restriction": fund["restriction"], "spend_rate": "4.5", "spend_periods": "12",
            "spend_unit": "quarter", "spend_lag_months": "0", "underwater_rule": "spend", "admin_fee_rate": "0",
            "admin_fee_mode": "included"}
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        bad = client.post(f"/funds/{fund['id']}/edit", data={**base, f"pct_{p['Pool 1']['id']}": "70"})
        assert bad.status_code == 400 and "add up to 70%" in bad.text
        ok = client.post(f"/funds/{fund['id']}/edit", follow_redirects=False,
                         data={**base, f"pct_{p['Pool 1']['id']}": "70", f"pct_{p['Pool 2']['id']}": "30"})
        assert ok.status_code == 303
        assert {m["pool"]: m["pct"] for m in allocations.fund_mix(conn, fund["id"])} == {"Pool 1": D("70"), "Pool 2": D("30")}

        gift = {"donor_id": donor, "fund_id": fund["id"], "gift_date": "2026-05-01", "amount": "1,000",
                "method": "check"}
        assert client.post("/gifts/new", data=gift, follow_redirects=False).status_code == 303
        assert client.post("/gifts/new", follow_redirects=False,
                           data={**gift, "custom_allocation": "1", f"pct_{p['Pool 3']['id']}": "100"}).status_code == 303
        bad = client.post("/gifts/new", data={**gift, "custom_allocation": "1", f"pct_{p['Pool 3']['id']}": "50"})
        assert bad.status_code == 400 and "add up to 50%" in bad.text
        slices = staff.rows(conn, """SELECT g.custom_allocation, gp.pool_id, gp.amount FROM gift g
                                     JOIN gift_pool gp ON gp.gift_id = g.id ORDER BY g.id, gp.amount DESC""")
        assert [(s["custom_allocation"], s["pool_id"], s["amount"]) for s in slices] == [
            (False, p["Pool 1"]["id"], D("700.00")), (False, p["Pool 2"]["id"], D("300.00")),
            (True, p["Pool 3"]["id"], D("1000.00"))]

        page = client.get(f"/funds/{fund['id']}").text
        assert "Value by pool" in page and "Default allocation" in page and "70%" in page
        assert "Pool 3" in page   # the special gift's pool shows even though it's not in the default
        assert "Default allocation" in client.get("/funds").text
        assert "Investment allocation" in client.get("/gifts/new").text
        assert "special gifts only" in client.get(f"/pools/{p['Pool 3']['id']}").text


@needs_db
def test_forms_show_plain_percentages(conn):
    p = pools(conn)
    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    allocations.set_fund_mix(conn, fund["id"], {p["Pool 1"]["id"]: D("60"), p["Pool 3"]["id"]: D("40")})
    lists = staff.gift_form_lists(conn)
    assert lists["mixes"][fund["id"]] == {p["Pool 1"]["id"]: "60", p["Pool 3"]["id"]: "40"}


@needs_db
def test_distribution_from_default_mix_or_one_pool(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    p = pools(conn)
    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    allocations.set_fund_mix(conn, fund["id"], {p["Pool 1"]["id"]: D("60"), p["Pool 3"]["id"]: D("40")})
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dmp_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    base = {"fund_id": fund["id"], "amount": "1000", "purpose": "Scholarships", "requested_by": "Dana"}
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        assert "Take the money from" in client.get("/distributions/new").text
        assert client.post("/distributions/new", data=base, follow_redirects=False).status_code == 303
        assert client.post("/distributions/new", follow_redirects=False,
                           data={**base, "source_pool": str(p["Pool 3"]["id"])}).status_code == 303
        assert client.post("/distributions/new", data={**base, "source_pool": "999"}).status_code == 400
        slices = staff.rows(conn, """SELECT x.source_pool_id, dp.pool_id, dp.amount FROM distribution x
                                     JOIN distribution_pool dp ON dp.distribution_id = x.id ORDER BY x.id, dp.amount DESC""")
        assert [(s["source_pool_id"], s["pool_id"], s["amount"]) for s in slices] == [
            (None, p["Pool 1"]["id"], D("600.00")), (None, p["Pool 3"]["id"], D("400.00")),
            (p["Pool 3"]["id"], p["Pool 3"]["id"], D("1000.00"))]
        page = client.get("/distributions").text
        assert "Pool 1, Pool 3" in page and "Default allocation" in page


@needs_db
def test_start_of_period_buy_in_vs_average_daily_balance(conn):
    p3 = pools(conn)["Pool 3"]
    f1, f2 = [r["id"] for r in staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 2")]
    for f in (f1, f2):
        allocations.set_fund_mix(conn, f, {p3["id"]: D("100")})
    ada = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]

    def gift(fund, when, amount):
        gid = conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method) "
                           "VALUES (%s, %s, %s, %s, 'check') RETURNING id", (ada, fund, when, amount)).fetchone()[0]
        allocations.set_gift_slices(conn, gid, D(amount), {p3["id"]: D("100")}, custom=False)
        invest_gifts(conn)

    gift(f1, date(2026, 1, 1), "1000")
    save_valuation(conn, staff.one(conn, "SELECT * FROM pool WHERE id = %s", (p3["id"],)), date(2026, 1, 31), "1000")
    gift(f2, date(2026, 2, 15), "1000")   # arrives halfway through February
    pool = staff.one(conn, "SELECT * FROM pool WHERE id = %s", (p3["id"],))
    adb, _ = staff.compute_valuation(conn, pool, date(2026, 2, 28), D("2100"))
    conn.execute("UPDATE pool SET share_method = 'start' WHERE id = %s", (p3["id"],))
    pool = staff.one(conn, "SELECT * FROM pool WHERE id = %s", (p3["id"],))
    start, _ = staff.compute_valuation(conn, pool, date(2026, 2, 28), D("2100"))
    share = lambda r, f: next(a.gain for a in r.allocations if a.fund_id == f)
    assert start.daily is None and adb.daily is not None
    assert share(start, f2) == D("50.00")           # bought in at the previous valuation: half the $100 gain
    assert share(adb, f2) < share(start, f2)         # by ADB it only counts from Feb 15


@needs_db
def test_tables_carry_dates_for_the_filter(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    fund = staff.one(conn, "SELECT * FROM fund ORDER BY number LIMIT 1")
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method) VALUES (%s, %s, '2026-03-02', 10, 'check')",
                 (donor, fund["id"]))
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dmp_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        page = client.get(f"/funds/{fund['id']}").text
        assert "data-filterable" in page and 'data-date="2026-03-02"' in page and "/static/tables.js" in page
        assert "data-filterable" in client.get(f"/pools/{fund['pool_id']}").text
        assert client.get("/static/tables.js").status_code == 200


@needs_db
def test_operating_fund_needs_no_spend_policy(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    p = pools(conn)
    fund = staff.one(conn, "SELECT * FROM fund WHERE number = '101'")
    url = f"/funds/{fund['id']}"
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dmp_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    base = {"name": fund["name"], "restriction": "board", f"pct_{p['Pool 1']['id']}": "100"}
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        assert "Spendable at policy" in client.get(url).text
        # Without the box, the policy is still required.
        assert client.post(f"{url}/edit", data=base).status_code == 400
        # With it, none of the policy fields are needed, and the saved policy is left alone.
        ok = client.post(f"{url}/edit", data={**base, "is_operating": "on"}, follow_redirects=False)
        assert ok.status_code == 303
        saved = staff.one(conn, "SELECT * FROM fund WHERE id = %s", (fund["id"],))
        assert saved["is_operating"] and saved["restriction"] == "board"
        policy = ("spend_rate", "spend_periods", "spend_unit", "spend_lag_months", "underwater_rule", "admin_fee_rate")
        assert [saved[k] for k in policy] == [fund[k] for k in policy]
        page = client.get(url).text
        assert "Spends by budget" in page and "Spendable at policy" not in page and "pane-spd" not in page
        assert "Spends by budget" in client.get("/funds").text
        # Other mistakes still show the form, with the stored policy ready if the box is unchecked.
        bad = client.post(f"{url}/edit", data={**base, "is_operating": "on", "name": " "})
        assert bad.status_code == 400 and "Give the fund a name" in bad.text and 'value="4.50"' in bad.text
