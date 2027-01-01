"""A new pledge takes the same allocation choices as a gift; payments follow the pledge's split."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import allocations, staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def app_client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS ps_test CASCADE")
        c.execute("CREATE SCHEMA ps_test")
        c.execute("SET search_path TO ps_test")
        c.execute(SCHEMA)
        seed(c)
        allocations.ensure_defaults(c)
        monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dps_test")
        for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
            monkeypatch.setenv(k, v)
        with TestClient(app, base_url="https://testserver") as client:
            client.post("/login", data={"token": "admin"})
            yield c, client
        c.execute("DROP SCHEMA ps_test CASCADE")


BASE = {"pledge_date": "2026-12-22", "first_due": "2026-12-22", "total_amount": "1000", "installments": "2",
        "frequency": "annual", "discount_rate": "0", "action": "save"}


@needs_db
def test_pledge_split_by_allocation_and_payment_prefill(app_client):
    conn, client = app_client
    funds = {f["number"]: f["id"] for f in staff.rows(conn, "SELECT id, number FROM fund")}
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ellison') RETURNING id").fetchone()[0]
    client.post("/allocations/new", data={"name": "Ellison standard", "donor_id": str(donor), "make_default": "1",
                                          "fund_id": [str(funds["101"]), str(funds["102"])], "pct": ["60", "40"]})
    alloc = staff.rows(conn, "SELECT id FROM fund_allocation")[0]["id"]
    assert "Ellison standard" in client.get(f"/pledges/new?donor_id={donor}").text

    preview = client.post("/pledges/new", data={**BASE, "donor_id": str(donor), "allocation_id": str(alloc),
                                                "action": "preview"})
    assert preview.status_code == 200 and "$600.00" in preview.text and "$400.00" in preview.text

    bad = client.post("/pledges/new", data={**BASE, "donor_id": str(donor), "allocation_id": str(alloc),
                                            "custom_allocation": "1", "pct_1": "100"})
    assert bad.status_code == 400 and "split across funds" in bad.text

    r = client.post("/pledges/new", follow_redirects=False,
                    data={**BASE, "donor_id": str(donor), "allocation_id": str(alloc)})
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    assert staff.rows(conn, "SELECT fund_id, allocation_id FROM pledge WHERE id = %s", (pid,))[0] == \
        {"fund_id": funds["101"], "allocation_id": alloc}
    page = client.get(f"/pledges/{pid}").text
    assert "Where the money goes" in page and "60%" in page and "Ellison standard" in page

    # Recording a payment fills the next installment, split the pledge's way.
    form = client.get(f"/gifts/new?pledge_id={pid}").text
    assert 'value="300.00"' in form and 'value="200.00"' in form

    # A split payment is accepted against the pledge.
    r = client.post("/gifts/new", follow_redirects=False,
                    data={"donor_id": str(donor), "gift_date": "2026-12-23", "method": "check", "pledge_id": str(pid),
                          "fund_id": [str(funds["101"]), str(funds["102"])], "amount": ["300", "200"]})
    assert r.status_code == 303
    assert 'value="300.00"' in client.get(f"/gifts/new?pledge_id={pid}").text  # second installment next


@needs_db
def test_one_fund_pledge_with_its_own_pool_mix(app_client):
    conn, client = app_client
    fund = staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 1")[0]["id"]
    pool = staff.rows(conn, "SELECT id FROM pool ORDER BY id LIMIT 1")[0]["id"]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Reyes') RETURNING id").fetchone()[0]
    r = client.post("/pledges/new", follow_redirects=False,
                    data={**BASE, "donor_id": str(donor), "allocation_id": "", "fund_id": str(fund),
                          "custom_allocation": "1", f"pct_{pool}": "100"})
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    assert staff.rows(conn, "SELECT pool_id, pct FROM pledge_pool_mix WHERE pledge_id = %s", (pid,))[0]["pool_id"] == pool
    form = client.get(f"/gifts/new?pledge_id={pid}").text
    assert 'value="1" checked id="custom-alloc"' in form


@needs_db
def test_rate_table_fills_new_pledges_and_a_different_rate_needs_a_reason(app_client):
    conn, client = app_client
    fund = staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 1")[0]["id"]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Reyes') RETURNING id").fetchone()[0]
    r = client.post("/setup/pledge-rates", follow_redirects=False,
                    data={"up_to": ["3", "", ""], "rate": ["4", "5.5", ""], "as_of": "2026-12-27", "basis": "test"})
    assert r.status_code == 303
    assert "Pledge discount rates" in client.get("/setup/accounts").text
    five_years = {**BASE, "installments": "5", "donor_id": str(donor), "allocation_id": "", "fund_id": str(fund)}

    # Blank rate: the table's rate for a 4-year pledge (the open-ended row).
    r = client.post("/pledges/new", follow_redirects=False, data={**five_years, "discount_rate": ""})
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    p = staff.rows(conn, "SELECT discount_rate, rate_source FROM pledge WHERE id = %s", (pid,))[0]
    assert p["discount_rate"] == Decimal("0.055") and p["rate_source"] == "table"

    bad = client.post("/pledges/new", data={**five_years, "discount_rate": "3"})
    assert bad.status_code == 400 and "5.50%" in bad.text and "Say why" in bad.text
    r = client.post("/pledges/new", follow_redirects=False,
                    data={**five_years, "discount_rate": "3", "rate_note": "Board-guaranteed gift"})
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    p = staff.rows(conn, "SELECT discount_rate, rate_source, rate_note FROM pledge WHERE id = %s", (pid,))[0]
    assert p == {"discount_rate": Decimal("0.03"), "rate_source": "typed", "rate_note": "Board-guaranteed gift"}


@needs_db
def test_split_pledge_where_it_is_listed(app_client):
    conn, client = app_client
    funds = {f["number"]: f["id"] for f in staff.rows(conn, "SELECT id, number FROM fund")}
    names = {f["number"]: f["name"] for f in staff.rows(conn, "SELECT number, name FROM fund")}
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Silver') RETURNING id").fetchone()[0]
    client.post("/allocations/new", data={"name": "Split", "donor_id": str(donor), "fund_id": [str(funds["101"]), str(funds["102"])],
                                          "pct": ["60", "40"]})
    alloc = staff.rows(conn, "SELECT id FROM fund_allocation")[0]["id"]
    r = client.post("/pledges/new", follow_redirects=False,
                    data={**BASE, "donor_id": str(donor), "allocation_id": str(alloc)})
    pid = int(r.headers["location"].rsplit("/", 1)[1])

    page = client.get(f"/donors/{donor}").text
    tile = page.split("<h2>Pledges</h2>")[1].split("</table>")[0]
    assert "<th>Pledged</th><th class=\"num\">Amount</th><th class=\"num\">Remaining</th><th>Allocation</th><th>Status</th>" in tile
    assert f'<a href="/pledges/{pid}">2026-12-22</a>' in tile and f'<a href="/allocations/{alloc}">Split</a>' in tile
    assert "Open" in tile and names["101"] not in tile and names["102"] not in tile

    for number, share in (("101", "$600.00"), ("102", "$400.00")):
        fund_page = client.get(f"/funds/{funds[number]}").text
        assert share in fund_page.split('id="open-pledges"')[1].split("</table>")[0]
    assert "$400.00" in client.get(f"/donors/{donor}/statement?year=2026").text
    assert "fund 101, 102" in client.get("/gifts/new").text

    # A pledge saved before splits existed still shows its one fund.
    conn.execute("DELETE FROM pledge_fund WHERE pledge_id = %s", (pid,))
    assert client.get(f"/donors/{donor}").status_code == 200
    assert "Silver" in client.get(f"/funds/{funds['101']}").text.split('id="open-pledges"')[1].split("</table>")[0]


@needs_db
def test_donor_pledge_status_and_no_allocation(app_client):
    conn, client = app_client
    fund = staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 1")[0]["id"]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Reyes') RETURNING id").fetchone()[0]
    r = client.post("/pledges/new", follow_redirects=False,
                    data={**BASE, "donor_id": str(donor), "allocation_id": "", "fund_id": str(fund)})
    pid = int(r.headers["location"].rsplit("/", 1)[1])

    def tile():
        return client.get(f"/donors/{donor}").text.split("<h2>Pledges</h2>")[1].split("</table>")[0]

    assert "None, one fund" in tile() and "Open" in tile()
    assert tile().count('<td class="num">$1,000.00</td>') == 2  # nothing paid: all of it remains
    for status, remaining in (("Partly paid", "$500.00"), ("Paid in full", "$0.00")):
        client.post("/gifts/new", data={"donor_id": str(donor), "gift_date": "2026-12-23", "method": "check",
                                        "pledge_id": str(pid), "fund_id": str(fund), "amount": "500"})
        assert status in tile() and f'<td class="num">{remaining}</td>' in tile()
    conn.execute("UPDATE pledge SET status = 'cancelled' WHERE id = %s", (pid,))
    assert "Cancelled" in tile() and '<td class="num">—</td>' in tile()

    # Two or more live pledges get a total, which leaves the cancelled one out.
    new = {**BASE, "donor_id": str(donor), "allocation_id": "", "fund_id": str(fund)}
    client.post("/pledges/new", data=new)
    assert 'class="total"' not in tile()
    client.post("/pledges/new", data={**new, "total_amount": "3000"})
    assert "without cancelled" in tile() and tile().count('<td class="num">$4,000.00</td>') == 2


@needs_db
def test_contract_name_on_the_new_pledge_form_and_pledge_page(app_client):
    conn, client = app_client
    fund = staff.rows(conn, "SELECT id FROM fund WHERE number = '101'")[0]["id"]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ellison') RETURNING id").fetchone()[0]
    data = {**BASE, "donor_id": str(donor), "fund_id": str(fund)}
    preview = client.post("/pledges/new", data={**data, "contract_name": "Ellison Library", "action": "preview"})
    assert 'value="Ellison Library"' in preview.text  # kept between preview and save

    named = client.post("/pledges/new", data={**data, "contract_name": "Ellison Library"}, follow_redirects=False)
    assert 'value="Ellison Library"' in client.get(named.headers["location"]).text

    plain = client.post("/pledges/new", data=data, follow_redirects=False).headers["location"]
    assert 'value="Ellison Pledge 2026-12-22 (2)"' in client.get(plain).text
    client.post(f"{plain}/contract-name", data={"contract_name": "Ellison Gym"})
    assert 'value="Ellison Gym"' in client.get(plain).text
    client.post(f"{plain}/contract", data={"contract": "CTR-0000009"})
    assert 'name="contract_name"' not in client.get(plain).text
    r = client.post(f"{plain}/contract-name", data={"contract_name": "Late"}, follow_redirects=False)
    assert "cf_error" in r.headers["location"]


@needs_db
def test_a_typed_but_unsaved_contract_name_is_used_when_creating(app_client, monkeypatch):
    import httpx
    from app import main

    conn, client = app_client
    fund = staff.rows(conn, "SELECT id FROM fund WHERE number = '101'")[0]["id"]
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Ellison', 7) RETURNING id").fetchone()[0]
    page = client.post("/pledges/new", data={**BASE, "donor_id": str(donor), "fund_id": str(fund)},
                       follow_redirects=False).headers["location"]
    sent = []

    class Fake:
        def post(self, path, json=None):
            sent.append(json)
            return httpx.Response(201, json={"id": 4242})

        def get(self, path, params=None):
            return httpx.Response(200, json={})

    monkeypatch.setattr(staff, "connected_tenant_entity", lambda conn: (1, 66745))
    monkeypatch.setattr(main, "campfire_client", lambda tenant: Fake())
    r = client.post(f"{page}/campfire-contract", data={"contract_name": "Ellison Gym"}, follow_redirects=False)
    assert "cf_note" in r.headers["location"] and [b["name"] for b in sent] == ["Ellison Gym"]
