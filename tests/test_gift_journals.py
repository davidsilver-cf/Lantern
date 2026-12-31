"""Gifts split across funds and their one Campfire journal per gift."""

from __future__ import annotations

import json
import os
from decimal import Decimal as D
from pathlib import Path

import httpx
import psycopg
import pytest

from app import allocations, gift_journals, staff
from app.campfire import CampfireClient
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()
ACCOUNTS = [{"id": 10, "number": "10500", "status": "ACTIVE"}, {"id": 11, "number": "41000", "status": "ACTIVE"},
            {"id": 12, "number": "14000", "status": "ACTIVE"}]


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS gj_test CASCADE")
        c.execute("CREATE SCHEMA gj_test")
        c.execute("SET search_path TO gj_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA gj_test CASCADE")


class FakeCampfire:
    def __init__(self):
        self.posted = []

    def handler(self, request):
        self.posted.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 9000 + len(self.posted)})


def fake_client(fake):
    return CampfireClient(httpx.Client(transport=httpx.MockTransport(fake.handler)), lambda force: "tok")


def ids(conn):
    pools = {p["name"]: p["id"] for p in staff.rows(conn, "SELECT id, name FROM pool")}
    funds = {f["number"]: f["id"] for f in staff.rows(conn, "SELECT id, number FROM fund")}
    return pools, funds


def test_split_gift_is_one_donation_one_receipt_one_journal(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    pools, funds = ids(conn)
    allocations.set_fund_mix(conn, funds["101"], {pools["Pool 1"]: D("60"), pools["Pool 3"]: D("40")})
    allocations.ensure_defaults(conn)
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Ada', 555) RETURNING id").fetchone()[0]
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dgj_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    base = {"donor_id": str(donor), "gift_date": "2026-12-01", "method": "check"}
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        dup = client.post("/gifts/new", data={**base, "fund_id": [str(funds["101"]), str(funds["101"])],
                                               "amount": ["1", "2"]})
        assert dup.status_code == 400 and "only once" in dup.text
        own = client.post("/gifts/new", data={**base, "fund_id": [str(funds["101"]), str(funds["102"])],
                                               "amount": ["1", "2"], "custom_allocation": "1",
                                               f"pct_{pools['Pool 2']}": "100"})
        assert own.status_code == 400 and "default pool mix" in own.text
        r = client.post("/gifts/new", follow_redirects=False,
                        data={**base, "fund_id": [str(funds["101"]), str(funds["102"])], "amount": ["1,000", "500"]})
        assert r.status_code == 303
        gifts = staff.rows(conn, "SELECT * FROM gift ORDER BY id")
        assert len(gifts) == 2 and gifts[0]["donation_id"] == gifts[1]["donation_id"] == gifts[0]["id"]
        assert gifts[0]["receipt_number"] == gifts[1]["receipt_number"]
        donation = gifts[0]["id"]
        page = client.get(f"/gifts/{gifts[1]['id']}/receipt").text
        assert "$1,500.00" in page and "designated as follows" in page and "Post to Campfire" not in page  # not connected

    e = gift_journals.build_entry(conn, donation)
    assert e.total == D("1500.00") and e.execution_id == f"gift-{donation}"
    debits = [(l.role, l.debit) for l in e.lines if l.debit]
    credits = sorted((l.role, l.credit) for l in e.lines if l.credit)
    assert debits == [("suspense", D("1000.00")), ("suspense", D("500.00"))]
    assert credits == [("contributions", D("400.00")), ("contributions", D("500.00")), ("contributions", D("600.00"))]
    pool1_tag, pool3_tag = 1489170, 1489172
    sus = e.lines[0]
    assert pool1_tag not in sus.tags and 1489182 in sus.tags and 1489173 in sus.tags  # fund 101, Contribution, no pool
    assert any(pool3_tag in l.tags for l in e.lines if l.credit)

    fake = FakeCampfire()
    posted = gift_journals.post(conn, fake_client(fake), donation, ACCOUNTS, 66745)
    assert posted.status == "posted" and len(fake.posted) == 1
    body = fake.posted[0]
    assert body["custom_field_endowment_process"] == "Contribution"
    assert {t["vendor"] for t in body["transactions"]} == {555}
    assert {t["account"] for t in body["transactions"]} == {10, 11}
    assert staff.rows(conn, "SELECT DISTINCT campfire_je_id FROM gift") == [{"campfire_je_id": 9001}]
    again = gift_journals.post(conn, fake_client(fake), donation, ACCOUNTS, 66745)
    assert again.status == "posted" and len(fake.posted) == 1


def test_what_never_posts(conn):
    pools, funds = ids(conn)
    allocations.ensure_defaults(conn)
    linked = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Bo', 7) RETURNING id").fetchone()[0]
    unlinked = conn.execute("INSERT INTO donor (name) VALUES ('Cy') RETURNING id").fetchone()[0]
    pledge = conn.execute("""INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency,
                                                 first_due, present_value)
                             VALUES (%s, %s, '2026-01-01', 1000, 1, 'annual', '2026-06-01', 1000) RETURNING id""",
                          (linked, funds["101"])).fetchone()[0]

    def gift(donor, **kw):
        cols = {"donor_id": donor, "fund_id": funds["101"], "gift_date": "2026-12-01", "amount": 100, "method": "check", **kw}
        gid = conn.execute(f"INSERT INTO gift ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
                           list(cols.values())).fetchone()[0]
        conn.execute("UPDATE gift SET donation_id = id WHERE id = %s", (gid,))
        return gid

    cases = {gift(unlinked): "customer", gift(linked, pledge_id=pledge): "Pledge payments", gift(linked, demo=True): "Sample"}
    for gid, why in cases.items():
        with pytest.raises(gift_journals.NotPostable, match=why):
            gift_journals.post(conn, fake_client(FakeCampfire()), gid, ACCOUNTS, 1)


def test_stock_gift_debits_investments_by_pool(conn):
    pools, funds = ids(conn)
    allocations.ensure_defaults(conn)
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Di', 8) RETURNING id").fetchone()[0]
    gid = conn.execute("""INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, stock_symbol, stock_shares)
                          VALUES (%s, %s, '2026-12-01', 250, 'stock', 'VTI', 1) RETURNING id""",
                       (donor, funds["101"])).fetchone()[0]
    conn.execute("UPDATE gift SET donation_id = id WHERE id = %s", (gid,))
    allocations.set_gift_slices(conn, gid, D("250"), allocations.all_mixes(conn)[funds["101"]], False)
    e = gift_journals.build_entry(conn, gid)
    assert [(l.role, l.debit) for l in e.lines if l.debit] == [("investments", D("250.00"))]
    assert 1489170 in e.lines[0].tags  # the pool the shares went into


def test_investment_transfer_moves_suspense_into_pools_once(conn):
    from datetime import date

    pools, funds = ids(conn)
    allocations.set_fund_mix(conn, funds["101"], {pools["Pool 1"]: D("60"), pools["Pool 3"]: D("40")})
    allocations.ensure_defaults(conn)
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Ed', 9) RETURNING id").fetchone()[0]
    gid = conn.execute("""INSERT INTO gift (donor_id, fund_id, gift_date, amount, method)
                          VALUES (%s, %s, '2026-12-01', 1000, 'wire') RETURNING id""", (donor, funds["101"])).fetchone()[0]
    conn.execute("UPDATE gift SET donation_id = id WHERE id = %s", (gid,))
    allocations.set_gift_slices(conn, gid, D("1000"), allocations.all_mixes(conn)[funds["101"]], False)
    fake = FakeCampfire()

    with pytest.raises(gift_journals.NotPostable, match="journal first"):
        gift_journals.post_transfer(conn, fake_client(fake), gid, ACCOUNTS, 1, date(2027, 1, 1))
    gift_journals.post(conn, fake_client(fake), gid, ACCOUNTS, 1)
    with pytest.raises(gift_journals.NotPostable, match="before the gift date"):
        gift_journals.post_transfer(conn, fake_client(fake), gid, ACCOUNTS, 1, date(2026, 11, 30))

    e = gift_journals.post_transfer(conn, fake_client(fake), gid, ACCOUNTS, 1, date(2027, 1, 1))
    assert e.status == "posted" and len(fake.posted) == 2
    assert sorted((l.role, l.debit) for l in e.lines if l.debit) == [("investments", D("400.00")), ("investments", D("600.00"))]
    assert [(l.role, l.credit) for l in e.lines if l.credit] == [("suspense", D("1000.00"))]
    body = fake.posted[1]
    assert body["date"] == "2027-01-01" and body["ref_number"] == f"LGI{gid}"
    assert body["custom_field_endowment_execution_id"] == f"gift-{gid}-invest"
    assert {t["account"] for t in body["transactions"]} == {10, 12}
    again = gift_journals.post_transfer(conn, fake_client(fake), gid, ACCOUNTS, 1, date(2027, 2, 1))
    assert again.status == "posted" and again.date == date(2027, 1, 1) and len(fake.posted) == 2


def test_stock_gift_has_nothing_to_move(conn):
    pools, funds = ids(conn)
    allocations.ensure_defaults(conn)
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Flo', 10) RETURNING id").fetchone()[0]
    gid = conn.execute("""INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, stock_symbol, stock_shares)
                          VALUES (%s, %s, '2026-12-01', 250, 'stock', 'VTI', 1) RETURNING id""",
                       (donor, funds["101"])).fetchone()[0]
    conn.execute("UPDATE gift SET donation_id = id WHERE id = %s", (gid,))
    gifts = gift_journals.donation_rows(conn, gid)
    assert "nothing to move" in gift_journals.transfer_blocker(conn, gifts, gift_journals.build_entry(conn, gid))
