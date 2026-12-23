"""Pledge -> Campfire Revenue 2.0 contract, created as Pending review."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest

from app import pledge_contracts as pc
from app import pledges as pledge_math
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


class FakeClient:
    def __init__(self, status=201):
        self.status, self.posts = status, []

    def post(self, path, json=None):
        self.posts.append((path, json))
        return httpx.Response(self.status, json={"id": 4242} if self.status == 201 else {"detail": "no"})


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS pcon_test CASCADE")
        c.execute("CREATE SCHEMA pcon_test")
        c.execute("SET search_path TO pcon_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA pcon_test CASCADE")


def make_pledge(conn, total="300.00", n=3, freq="monthly", customer=25372277, demo=False):
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id, demo) VALUES ('Silver Family Foundation', %s, %s) "
                         "RETURNING id", (customer, demo)).fetchone()[0]
    fund = conn.execute("SELECT id FROM fund ORDER BY number LIMIT 1").fetchone()[0]
    first = date(2026, 12, 22)
    rows = pledge_math.schedule(Decimal(total), n, freq, first, first, Decimal(0))
    pid = conn.execute("""INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency,
                          first_due, present_value) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                       (donor, fund, first, total, n, freq, first, total)).fetchone()[0]
    for r in rows:
        conn.execute("INSERT INTO pledge_installment (pledge_id, seq, due_date, amount) VALUES (%s, %s, %s, %s)",
                     (pid, r.seq, r.due_date, r.amount))
    return pid


@needs_db
def test_even_pledge_becomes_pending_review_contract(conn):
    pid = make_pledge(conn)
    client = FakeClient()
    assert pc.create(conn, client, pid, 66745) == [4242]
    path, body = client.posts[0]
    fund = conn.execute("SELECT campfire_tag_id FROM fund ORDER BY number LIMIT 1").fetchone()[0]
    assert fund in body["tags"]  # the fund's tag rides on the contract (Campfire has no line tags)
    assert path == pc.CONTRACT_PATH
    assert body["status"] == "PENDING_REVIEW" and body["client"] == 25372277 and body["entity"] == 66745
    assert body["payment_term"] is None and body["crm_opportunity_id"] == f"lantern-pledge-{pid}"
    assert (body["service_start"], body["service_end"]) == ("2026-12-22", "2027-03-21")
    line = body["lines"][0]
    assert line["product"] == 840507 and line["billing_cadence"] == "MONTHLY" and line["billing_timing"] == "ADVANCE"
    assert line["transaction_price"] == 300.0
    assert line["invoice_calculation"] == "FIXED_QUANTITY" and line["is_mrr"] is False
    assert conn.execute("SELECT campfire_contract_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0] == 4242
    with pytest.raises(pc.ContractError, match="already has its"):
        pc.create(conn, client, pid, 66745)
    assert len(client.posts) == 1


@needs_db
def test_uneven_schedule_is_refused_without_calling_campfire(conn):
    pid = make_pledge(conn)
    conn.execute("UPDATE pledge_installment SET amount = amount + 50 WHERE pledge_id = %s AND seq = 1", (pid,))
    conn.execute("UPDATE pledge_installment SET amount = amount - 50 WHERE pledge_id = %s AND seq = 2", (pid,))
    client = FakeClient()
    with pytest.raises(pc.ContractError, match="custom schedule"):
        pc.create(conn, client, pid, 66745)
    assert client.posts == []


@needs_db
def test_unlinked_and_sample_donors_are_refused(conn):
    with pytest.raises(pc.ContractError, match="Link the donor"):
        pc.create(conn, FakeClient(), make_pledge(conn, customer=None), 66745)
    with pytest.raises(pc.ContractError, match="Sample"):
        pc.create(conn, FakeClient(), make_pledge(conn, demo=True), 66745)


@needs_db
def test_refusal_is_saved_on_the_pledge(conn):
    pid = make_pledge(conn, total="1000.00", n=3, freq="annual")
    with pytest.raises(pc.ContractError, match="permission"):
        pc.create(conn, FakeClient(status=403), pid, 66745)
    err, cid = conn.execute("SELECT campfire_contract_error, campfire_contract_id FROM pledge WHERE id = %s",
                            (pid,)).fetchone()
    assert "permission" in err and cid is None


def test_pledge_page_title_stays_plain():
    tpl = (Path(__file__).parent.parent / "app" / "templates" / "pledge_detail.html").read_text()
    assert "{% block title %}Pledge{% endblock %}" in tpl


@needs_db
def test_split_pledge_becomes_one_tagged_contract_per_fund(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="1000.00", n=2, freq="annual")
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("60")), (f2, Decimal("40"))], None)

    class Counting(FakeClient):
        n = 0

        def post(self, path, json=None):
            self.posts.append((path, json))
            Counting.n += 1
            return httpx.Response(201, json={"id": 5000 + Counting.n})

    client = Counting()
    assert pc.create(conn, client, pid, 66745) == [5001, 5002]
    bodies = [b for _, b in client.posts]
    assert [b["lines"][0]["transaction_price"] for b in bodies] == [600.0, 400.0]
    tags = [set(b["tags"]) for b in bodies]
    t1, t2 = [conn.execute("SELECT campfire_tag_id FROM fund WHERE id = %s", (f,)).fetchone()[0] for f in (f1, f2)]
    assert t1 in tags[0] and t2 not in tags[0] and t2 in tags[1]
    assert {b["crm_opportunity_id"] for b in bodies} == {f"lantern-pledge-{pid}-f{f1}", f"lantern-pledge-{pid}-f{f2}"}
    assert pledge_split.payment_lines(conn, pid, Decimal("500")) == [
        {"fund_id": f1, "amount": "300.00"}, {"fund_id": f2, "amount": "200.00"}]
    with pytest.raises(pc.ContractError, match="contracts\\."):
        pc.create(conn, client, pid, 66745)


@needs_db
def test_partial_failure_keeps_the_made_contract_and_retries_the_rest(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="1000.00", n=2, freq="annual")
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("50")), (f2, Decimal("50"))], None)

    class FailSecond(FakeClient):
        def post(self, path, json=None):
            self.posts.append((path, json))
            return httpx.Response(201 if len(self.posts) == 1 else 500, json={"id": 7001})

    with pytest.raises(pc.ContractError, match="1 of the pledge's contracts"):
        pc.create(conn, FailSecond(), pid, 66745)
    retry = FakeClient()
    assert pc.create(conn, retry, pid, 66745) == [4242]
    assert len(retry.posts) == 1
