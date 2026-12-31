"""Pledge -> Campfire Revenue 2.0 contract, created as Pending review."""

from __future__ import annotations

import os
import threading
import time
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
    assert pc.create(conn, client, pid, 66745) == 4242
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
def test_uneven_schedule_goes_as_a_custom_schedule_split_by_fund(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="1000.00", n=3, freq="annual")
    conn.execute("UPDATE pledge_installment SET amount = amount + 100 WHERE pledge_id = %s AND seq = 1", (pid,))
    conn.execute("UPDATE pledge_installment SET amount = amount - 100 WHERE pledge_id = %s AND seq = 3", (pid,))
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("50")), (f2, Decimal("50"))], None)

    class Made(FakeClient):
        def post(self, path, json=None):
            self.posts.append((path, json))
            return httpx.Response(201, json={"id": 4242, "contract_number": "CTR-0000002"})

        def get(self, path, params=None):
            self.posts.append((path, None))
            return httpx.Response(200, json={"blocker": "Set revenue dates"})

    client = Made()
    assert pc.create(conn, client, pid, 66745) == 4242
    body = client.posts[0][1]
    assert body["custom_contract_id"] == f"lantern-pledge-{pid}"
    assert {l["billing_cadence"] for l in body["lines"]} == {"CUSTOM"}
    sched = body["custom_schedule"]
    assert len(sched) == 6 and {e["line_key"] for e in sched} == {f"fund-{f1}", f"fund-{f2}"}
    for l in body["lines"]:
        assert sum(e["amount"] for e in sched if e["line_key"] == l["key"]) == l["transaction_price"]
    assert sum(e["amount"] for e in sched) == 1000.0
    assert client.posts[1][0] == "/rev/api/v1/contracts/4242/activation-check"
    assert conn.execute("SELECT campfire_contract_number, campfire_activation_note FROM pledge WHERE id = %s",
                        (pid,)).fetchone() == ("CTR-0000002", "Set revenue dates")


@needs_db
def test_unlinked_and_sample_donors_are_refused(conn):
    with pytest.raises(pc.ContractError, match="Link the donor"):
        pc.create(conn, FakeClient(), make_pledge(conn, customer=None), 66745)
    with pytest.raises(pc.ContractError, match="Sample"):
        pc.create(conn, FakeClient(), make_pledge(conn, demo=True), 66745)


@needs_db
def test_refusal_is_saved_on_the_pledge(conn):
    pid = make_pledge(conn, total="1000.00", n=3, freq="annual")
    with pytest.raises(pc.ContractError, match="Contracts \\(Revenue\\) at Write"):
        pc.create(conn, FakeClient(status=403), pid, 66745)
    err, cid = conn.execute("SELECT campfire_contract_error, campfire_contract_id FROM pledge WHERE id = %s",
                            (pid,)).fetchone()
    assert "reconnect" in err and cid is None


def test_pledge_page_title_stays_plain():
    tpl = (Path(__file__).parent.parent / "app" / "templates" / "pledge_detail.html").read_text()
    assert "{% block title %}Pledge{% endblock %}" in tpl


@needs_db
def test_split_pledge_becomes_one_contract_with_a_line_per_fund(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="100000.00", n=2, freq="annual")
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("60")), (f2, Decimal("40"))], None)
    client = FakeClient()
    assert pc.create(conn, client, pid, 66745) == 4242
    assert len(client.posts) == 1
    body = client.posts[0][1]
    assert [l["transaction_price"] for l in body["lines"]] == [60000.0, 40000.0]
    assert body["lines"][0]["description"].startswith("Fund 101 Scholarship Fund:")
    assert body["lines"][1]["description"].startswith("Fund 102 Faculty Chair Fund:")
    t1, t2 = [conn.execute("SELECT campfire_tag_id FROM fund WHERE id = %s", (f,)).fetchone()[0] for f in (f1, f2)]
    assert t1 not in body["tags"] and t2 not in body["tags"]
    assert t1 in body["lines"][0]["tags"] and t2 in body["lines"][1]["tags"] and t2 not in body["lines"][0]["tags"]
    assert 1489173 in body["tags"] and 1492603 in body["tags"]  # Contribution, and both funds are perpetual
    assert body["crm_opportunity_id"] == f"lantern-pledge-{pid}"
    assert conn.execute("SELECT count(DISTINCT campfire_contract_id), count(*) FROM pledge_contract "
                        "WHERE pledge_id = %s", (pid,)).fetchone() == (1, 2)
    with pytest.raises(pc.ContractError, match="already has its"):
        pc.create(conn, client, pid, 66745)


@needs_db
def test_per_fund_contracts_are_replaced_by_one_unless_billed(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="100000.00", n=2, freq="annual")
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund ORDER BY number LIMIT 2").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("50")), (f2, Decimal("50"))], None)
    for f, cid in ((f1, 901), (f2, 902)):  # made the old way
        conn.execute("INSERT INTO pledge_contract VALUES (%s, %s, %s)", (pid, f, cid))
    conn.execute("UPDATE pledge SET campfire_contract_id = 901 WHERE id = %s", (pid,))
    p = pc.load(conn, pid)
    assert pc.old_contracts(p) == [901, 902] and "Replace" in pc.blocker(p)
    with pytest.raises(pc.ContractError, match="Replace"):
        pc.create(conn, FakeClient(), pid, 66745)

    conn.execute("INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract) VALUES (1, 1, 25372277, 902)")
    client = FakeClient()
    with pytest.raises(pc.ContractError, match="already invoiced"):
        pc.combine(conn, client, pid, 66745)
    assert client.posts == []
    conn.execute("DELETE FROM campfire_invoice")

    assert pc.combine(conn, client, pid, 66745) == (4242, [901, 902])
    assert len(client.posts[0][1]["lines"]) == 2
    assert pc.retired(conn, pid) == [901, 902]
    assert conn.execute("SELECT DISTINCT campfire_contract_id FROM pledge_contract WHERE pledge_id = %s",
                        (pid,)).fetchall() == [(4242,)]
    assert conn.execute("SELECT campfire_contract_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0] == 4242
    with pytest.raises(pc.ContractError, match="already has one"):
        pc.combine(conn, client, pid, 66745)


class BrokenClient:
    def __init__(self, exc):
        self.exc = exc

    def post(self, path, json=None):
        raise self.exc


@needs_db
@pytest.mark.parametrize("exc, says", [(httpx.ReadTimeout("slow"), "can't tell whether"),
                                       (httpx.ConnectError("down"), "wasn't created")])
def test_no_answer_from_campfire_is_explained_and_kept(conn, exc, says):
    pid = make_pledge(conn)
    with pytest.raises(pc.ContractError, match=says):
        pc.create(conn, BrokenClient(exc), pid, 66745)
    contract, error = conn.execute("SELECT campfire_contract_id, campfire_contract_error FROM pledge WHERE id = %s",
                                   (pid,)).fetchone()
    assert contract is None and says in error


@needs_db
def test_two_clicks_at_once_make_one_contract(conn):
    """The second request waits for the first, then finds its contract."""
    pid = make_pledge(conn)

    class Slow(FakeClient):
        def post(self, path, json=None):
            time.sleep(0.5)
            return super().post(path, json)

    client, results = Slow(), []

    def click():
        with psycopg.connect(DB_URL, options="-csearch_path=pcon_test") as c:
            try:
                results.append(pc.create(c, client, pid, 66745))
            except pc.ContractError as exc:
                results.append(str(exc))

    clicks = [threading.Thread(target=click) for _ in range(2)]
    for t in clicks:
        t.start()
    for t in clicks:
        t.join()
    assert len(client.posts) == 1
    assert sorted(results, key=str) == [4242, "This pledge already has its Campfire contract, 4242."]


@needs_db
def test_setup_sheet_and_linking_a_contract_made_by_hand(conn):
    from app import pledge_split

    pid = make_pledge(conn, total="100000.00", n=2, freq="annual")
    f1, f2 = [r[0] for r in conn.execute("SELECT id FROM fund WHERE number IN ('101', '106') ORDER BY number").fetchall()]
    pledge_split.save(conn, pid, [(f1, Decimal("50")), (f2, Decimal("50"))], None)
    sheet = pc.setup_sheet(conn, pid)
    assert [l["amount"] for l in sheet["lines"]] == [Decimal("50000.00"), Decimal("50000.00")]
    assert sheet["lines"][1]["tags"] == ["106 Operating Fund", "With Donor Restrictions - Temporary", "Contribution"]
    assert sheet["tags"] == ["Contribution"]  # restrictions differ, so only the activity is shared
    assert sheet["lines"][0]["cadence"] == "Annual"

    assert pc.parse_link("https://app.meetcampfire.com/revenue/contracts/14830") == (14830, None)
    assert pc.parse_link(" ctr-0000002 ") == (None, "CTR-0000002")
    assert "first time" in pc.link(conn, pid, "CTR-0000002")
    with pytest.raises(pc.ContractError, match="already has"):
        pc.create(conn, FakeClient(), pid, 66745)
    conn.execute("INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, contract_label) "
                 "VALUES (9, 1, 25372277, 14830, 'CTR-0000002 · Pledge')")
    pc.resolve_numbers(conn)
    assert conn.execute("SELECT campfire_contract_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0] == 14830
    assert conn.execute("SELECT count(*) FROM pledge_contract WHERE pledge_id = %s AND campfire_contract_id = 14830",
                        (pid,)).fetchone()[0] == 2
    with pytest.raises(ValueError, match="Remove from this pledge"):  # an empty box isn't a removal
        pc.link(conn, pid, "")
    assert "CTR-0000002 (id 14830) is still in Campfire" in pc.unlink(conn, pid)
    assert conn.execute("SELECT campfire_contract_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0] is None


@needs_db
def test_contract_is_named_by_donor_and_pledge_date(conn):
    first = make_pledge(conn)
    second = make_pledge(conn)  # same donor name, same day
    other_day = make_pledge(conn)
    conn.execute("UPDATE pledge SET pledge_date = '2026-12-01' WHERE id = %s", (other_day,))
    names = []
    for pid in (first, second, other_day):
        client = FakeClient()
        pc.create(conn, client, pid, 66745)
        body = client.posts[0][1]
        assert body["custom_contract_id"] == f"lantern-pledge-{pid}"  # still the duplicate guard
        assert pc.setup_sheet(conn, pid)["name"] == body["name"]  # by hand and by API match
        names.append(body["name"])
    assert names == ["Silver Family Foundation Pledge 2026-12-22", "Silver Family Foundation Pledge 2026-12-22 (2)",
                     "Silver Family Foundation Pledge 2026-12-01"]


@needs_db
def test_staff_can_override_the_contract_name_until_the_contract_exists(conn):
    pid = make_pledge(conn)
    default = "Silver Family Foundation Pledge 2026-12-22"
    pc.rename(conn, pid, "  Silver   Library Campaign ")
    assert pc.setup_sheet(conn, pid)["name"] == "Silver Library Campaign"
    pc.rename(conn, pid, "")
    assert pc.setup_sheet(conn, pid)["name"] == default
    pc.rename(conn, pid, default)  # saving the default unchanged isn't an override
    assert conn.execute("SELECT contract_name FROM pledge WHERE id = %s", (pid,)).fetchone()[0] is None
    with pytest.raises(ValueError, match="200 characters"):
        pc.rename(conn, pid, "x" * 201)
    pc.rename(conn, pid, "Silver Library Campaign")
    client = FakeClient()
    pc.create(conn, client, pid, 66745)
    assert client.posts[0][1]["name"] == "Silver Library Campaign"
    with pytest.raises(ValueError, match="Rename it in Campfire"):
        pc.rename(conn, pid, "Too late")
