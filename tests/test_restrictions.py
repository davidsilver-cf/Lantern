"""Donor restrictions: copied onto each contribution, kept there, reclassified when updated."""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import httpx
import psycopg
import pytest

from app import demo, gift_journals, pledge_journals, restrictions, staff
from app.campfire import CampfireClient
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()
ACCOUNTS = [{"id": i, "number": n, "status": "ACTIVE"}
            for i, n in ((10, "10500"), (11, "41000"), (12, "14000"), (13, "49000"))]
WITHOUT, TEMP, PERM = 1492601, 1492602, 1492603


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS dr_test CASCADE")
        c.execute("CREATE SCHEMA dr_test")
        c.execute("SET search_path TO dr_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA dr_test CASCADE")


@pytest.fixture
def web(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Ddr_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        client.post("/login", data={"token": "admin"})
        yield client


class Fake:
    def __init__(self, status=201):
        self.posted, self.status = [], status

    @property
    def client(self):
        def handler(request):
            self.posted.append(json.loads(request.content))
            return httpx.Response(self.status, json={"id": 9000 + len(self.posted)})
        return CampfireClient(httpx.Client(transport=httpx.MockTransport(handler)), lambda force: "tok")


def fund(conn, number):
    return conn.execute("SELECT id FROM fund WHERE number = %s", (number,)).fetchone()[0]


def donor(web, conn, restriction="", note=""):
    r = web.post("/donors/new", data={"name": "Ada", "restriction": restriction, "restriction_note": note})
    did = int(r.headers["location"].rsplit("/", 1)[1])
    conn.execute("UPDATE donor SET campfire_customer_id = 555 WHERE id = %s", (did,))
    return did


def give(web, did, fund_ids, when="2026-01-10", **kw):
    r = web.post("/gifts/new", data={"donor_id": did, "gift_date": when, "method": "check",
                                     "fund_id": fund_ids, "amount": ["1000"] * len(fund_ids), **kw})
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/")[2])


def classes(conn, gid):
    return [(g["restriction"], g["restriction_note"]) for g in gift_journals.donation_rows(conn, gid)]


def tags_balance(body):
    """Debits less credits per restriction tag."""
    out = {}
    for l in body["transactions"]:
        (tag,) = {t["id"] for t in l["tags"]} & {WITHOUT, TEMP, PERM}
        out[tag] = out.get(tag, D(0)) + D(l.get("debit_amount_native", "0")) - D(l.get("credit_amount_native", "0"))
    return out


def test_changing_the_donor_leaves_older_gifts_alone(web, conn):
    """Dave's example: temporary today, permanent six months later, only new money is permanent."""
    did = donor(web, conn, "temporary", "Nursing")
    first = give(web, did, [fund(conn, "101")])
    web.post(f"/donors/{did}/edit", data={"name": "Ada", "restriction": "permanent", "restriction_note": "Forever"})
    second = give(web, did, [fund(conn, "101")], "2026-07-10")
    assert classes(conn, first) == [("temporary", "Nursing")]
    assert classes(conn, second) == [("permanent", "Forever")]
    page = web.get(f"/donors/{did}").text
    assert "Temporarily restricted" in page and "Permanently restricted" in page
    # A fund's own change doesn't reach back either.
    plain = give(web, donor(web, conn), [fund(conn, "101")])
    conn.execute("UPDATE fund SET restriction = 'temporary' WHERE number = '101'")
    assert classes(conn, plain) == [("permanent", None)]


def test_donor_wins_over_fund_except_pass_through(web, conn):
    conn.execute("UPDATE fund SET restriction = 'pass_through' WHERE number = '103'")
    did = donor(web, conn, "temporary")
    funds = [fund(conn, n) for n in ("101", "106", "103")]
    assert [c for c, _ in classes(conn, give(web, did, funds))] == ["temporary", "temporary", "pass_through"]
    assert [c for c, _ in classes(conn, give(web, did, funds, restriction="fund"))] == ["permanent", "board", "pass_through"]
    assert [c for c, _ in classes(conn, give(web, did, funds[:1], restriction="board"))] == ["board"]
    bad = web.post("/gifts/new", data={"donor_id": did, "gift_date": "2026-01-10", "method": "check",
                                       "fund_id": funds[:1], "amount": ["5"], "restriction": "nope"})
    assert bad.status_code == 400
    assert web.post("/donors/new", data={"name": "B", "restriction": "nope"}).status_code == 400


def test_unposted_gift_just_changes_and_posts_in_the_new_class(web, conn):
    did = donor(web, conn, "temporary")
    gid = give(web, did, [fund(conn, "101")])
    assert "Say why" in web.post(f"/gifts/{gid}/restriction", data={"restriction": "permanent"}).text
    assert web.post(f"/gifts/{gid}/restriction", data={"restriction": "permanent", "reason": "Amended"}).status_code == 303
    page = web.get(f"/gifts/{gid}/receipt").text
    assert "Amended" in page and "Reclassifying entry" not in page
    fake = Fake()
    gift_journals.post(conn, fake.client, gid, ACCOUNTS, 1)
    assert tags_balance(fake.posted[0]) == {PERM: 0}


@pytest.mark.parametrize("invested", [False, True])
def test_posted_gift_is_reclassified_not_edited(web, conn, invested):
    did = donor(web, conn, "temporary")
    gid = give(web, did, [fund(conn, "101")])
    fake = Fake()
    gift_journals.post(conn, fake.client, gid, ACCOUNTS, 1)
    if invested:
        gift_journals.post_transfer(conn, fake.client, gid, ACCOUNTS, 1, date(2026, 2, 1))
    web.post(f"/gifts/{gid}/restriction", data={"restriction": "permanent", "reason": "Amended"})
    assert "Reclassifying entry" in web.get(f"/gifts/{gid}/receipt").text
    gift = gift_journals.donation_rows(conn, gid)[0]
    assert (gift["booked"], gift["restriction"]) == ("temporary", "permanent")
    with pytest.raises(gift_journals.NotPostable, match="before the gift date"):
        restrictions.post_reclass(conn, fake.client, gift, ACCOUNTS, 1, date(2025, 1, 1))
    assert restrictions.post_reclass(conn, Fake(400).client, gift, ACCOUNTS, 1, date(2026, 7, 1)).status == "failed"
    n = len(fake.posted)
    assert restrictions.post_reclass(conn, fake.client, gift, ACCOUNTS, 1, date(2026, 7, 1)).status == "posted"
    body = fake.posted[n]
    assert tags_balance(body) == {TEMP: 0, PERM: 0}  # each class balances on its own
    assert {t["account"] for t in body["transactions"]} == {13, 12 if invested else 10}
    released = [t for t in body["transactions"] if t["account"] == 13]
    assert released[0]["debit_amount_native"] == "1000.00" and TEMP in [t["id"] for t in released[0]["tags"]]
    # Posted once, and the original journal still shows what was posted.
    with pytest.raises(gift_journals.NotPostable, match="right class"):
        restrictions.post_reclass(conn, fake.client, gift_journals.donation_rows(conn, gid)[0], ACCOUNTS, 1, date(2026, 7, 1))
    assert {l.restriction for l in gift_journals.build_entry(conn, gid).lines} == {"temporary"}
    assert "Reclassified in Campfire" in web.get(f"/gifts/{gid}/receipt").text
    if not invested:  # the later move into investments follows the new class
        gift_journals.post_transfer(conn, fake.client, gid, ACCOUNTS, 1, date(2026, 8, 1))
        assert tags_balance(fake.posted[-1]) == {PERM: 0}


def test_transfer_before_the_reclass_keeps_campfires_class(web, conn):
    did = donor(web, conn, "temporary")
    gid = give(web, did, [fund(conn, "101")])
    fake = Fake()
    gift_journals.post(conn, fake.client, gid, ACCOUNTS, 1)
    web.post(f"/gifts/{gid}/restriction", data={"restriction": "permanent", "reason": "Amended"})
    gift_journals.post_transfer(conn, fake.client, gid, ACCOUNTS, 1, date(2026, 2, 1))
    assert tags_balance(fake.posted[-1]) == {TEMP: 0}


def test_pledge_and_its_payments_keep_the_pledges_restriction(web, conn):
    did = donor(web, conn, "board")
    f = fund(conn, "101")  # a permanently restricted fund
    r = web.post("/pledges/new", data={"donor_id": did, "fund_id": f, "pledge_date": "2026-01-01", "first_due": "2026-01-01",
                                       "total_amount": "1000", "installments": "1", "frequency": "annual", "action": "save"})
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    web.post(f"/donors/{did}/edit", data={"name": "Ada", "restriction": "temporary"})
    gid = give(web, did, [f], pledge_id=str(pid))
    assert classes(conn, gid) == [("board", None)]
    refused = web.post(f"/gifts/{gid}/restriction", data={"restriction": "permanent", "reason": "x"})
    assert "its pledge&#39;s restriction" in refused.text or "its pledge's restriction" in refused.text
    # Without donor restrictions: temporary until paid (PR 57), then released, whatever the fund is.
    assert all(TEMP in l.tags for l in pledge_journals.build_entry(conn, pid).lines)
    assert "until paid" in web.get(f"/pledges/{pid}").text
    conn.execute("INSERT INTO pledge_journal (pledge_id, status) VALUES (%s, 'posted')", (pid,))
    e, _, _ = pledge_journals.build_release(conn, date(2026, 1, 31))
    assert [TEMP in e.lines[0].tags, WITHOUT in e.lines[1].tags] == [True, True]
    locked = web.post(f"/pledges/{pid}/restriction", data={"restriction": "permanent"})
    assert "already%20in%20Campfire" in locked.headers["location"]


def test_open_pledge_can_be_updated_with_its_payments(web, conn):
    did = donor(web, conn)
    f = fund(conn, "101")
    r = web.post("/pledges/new", data={"donor_id": did, "fund_id": f, "pledge_date": "2026-01-01", "first_due": "2026-01-01",
                                       "total_amount": "1000", "installments": "1", "frequency": "annual", "action": "save"})
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    gid = give(web, did, [f], pledge_id=str(pid))
    web.post(f"/pledges/{pid}/restriction", data={"restriction": "temporary", "restriction_note": "Lab"})
    assert classes(conn, gid) == [("temporary", "Lab")]
    web.post(f"/pledges/{pid}/restriction", data={"restriction": "fund"})
    assert classes(conn, gid) == [("permanent", None)]


def test_demo_data_carries_restrictions_and_old_demo_data_gets_them_once(conn):
    with conn.transaction():
        demo.load(conn, today=date(2026, 1, 15))
    q = """SELECT g.restriction, min(g.gift_date), max(g.gift_date) FROM gift g JOIN donor d ON d.id = g.donor_id
           WHERE d.name LIKE 'Margaret%' GROUP BY 1 ORDER BY 2"""
    before = conn.execute(q).fetchall()
    assert [r[0] for r in before] == ["temporary", "permanent"] and before[0][2] < date(2025, 7, 1) <= before[1][1]
    conn.execute("UPDATE gift SET restriction = NULL")
    conn.execute("UPDATE donor SET restriction = NULL")
    conn.execute("DELETE FROM app_setting WHERE key = 'demo_restrictions'")
    conn.execute(SCHEMA)
    demo.backfill_restrictions(conn)
    assert conn.execute(q).fetchall() == before
    conn.execute("UPDATE donor SET restriction = 'board' WHERE name LIKE 'Margaret%'")
    demo.backfill_restrictions(conn)
    assert conn.execute("SELECT restriction FROM donor WHERE name LIKE 'Margaret%'").fetchone()[0] == "board"
    demo.clear(conn)
    assert not conn.execute("SELECT 1 FROM app_setting WHERE key = 'demo_restrictions'").fetchone()
