"""A Campfire invoice that differs from its pledge is flagged (Dave, 2027-01-01)."""

from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from app import batch_invest, pledge_differences, pledge_invoices, restrictions
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_payments import F101, F105, TEMP, payment
from tests.test_pledge_payments import pledge as made  # noqa: F401

pytestmark = needs_db
PERM, CONTRIBUTION, INV = 1492603, 1489173, 32081983


@pytest.fixture
def pledge(made):  # noqa: F811
    """Dave's pledge, with its first payment due the day INV-0000003 is dated."""
    made[0].execute("UPDATE pledge_installment SET due_date = '2026-12-01' WHERE pledge_id = %s AND seq = 1", (made[2],))
    return made


def invoice(conn, *lines, iid=INV):
    """Set the invoice's lines to (amount, tag, tag...) as Campfire sent them."""
    conn.execute("UPDATE campfire_invoice SET lines = %s WHERE id = %s",
                 (Jsonb([{"amount": a, "tags": [CONTRIBUTION, *t]} for a, *t in lines]), iid))


def texts(conn, pid):
    return [(d["kind"], d["text"]) for d in pledge_differences.find(conn, pid)]


def test_daves_invoice_is_temporary_and_the_pledge_permanent(pledge):
    conn, web, pid, funds, _ = pledge
    payment(conn)
    invoice(conn, ("6250.00", F101, TEMP), ("6250.00", F105, TEMP))
    assert texts(conn, pid) == []
    page = web.get(f"/pledges/{pid}").text
    assert "don't agree" not in page and "Invoice differs" not in web.get("/pledges").text
    restrictions.change_pledge(conn, pid, "permanent", "")
    assert texts(conn, pid) == [
        ("tags", "101 Scholarship Fund is tagged temporarily restricted in Campfire, but the pledge says permanently restricted."),
        ("tags", "105 Athletics Fund is tagged temporarily restricted in Campfire, but the pledge says permanently restricted.")]
    web.post(f"/pledges/{pid}/payments/71")
    donation = conn.execute("SELECT min(donation_id) FROM gift").fetchone()[0]
    for path in (f"/pledges/{pid}", f"/gifts/{donation}/receipt", "/invest"):
        assert "INV-0000003: 101 Scholarship Fund is tagged temporarily restricted" in web.get(path).text, path
    assert "Invoice differs" in web.get("/pledges").text
    w = batch_invest.waiting(conn)[0]
    assert w["blocked"] is None and len(w["differs"]) == 2  # flagged, not stopped
    # Invested as permanent, then the pledge is changed to match Campfire: the entry is now the odd one out.
    conn.execute("INSERT INTO gift_transfer (donation_id, invested_on, status) VALUES (%s, '2026-12-31', 'posted')", (donation,))
    restrictions.change_pledge(conn, pid, "temporary", "")
    assert [k for k, _ in texts(conn, pid)] == ["payment", "payment"]
    assert "101 Scholarship Fund went into the pools as permanently restricted" in web.get(f"/pledges/{pid}").text


def test_funds_shares_and_schedule(pledge):
    conn, web, pid, funds, _ = pledge
    payment(conn)
    assert pledge_differences.unread(conn, pid) and texts(conn, pid) == []  # lines not read: say so, don't guess
    assert "share every invoice" in web.get(f"/pledges/{pid}").text.replace("hasn't shared", "share")
    invoice(conn, ("8000.00", F101, TEMP), ("4500.00", F105, TEMP))
    assert [k for k, _ in texts(conn, pid)] == ["split", "split"]
    assert "101 Scholarship Fund is $8,000.00 in Campfire, but the pledge's split makes it $6,250.00." in texts(conn, pid)[0][1]
    other = conn.execute("SELECT campfire_tag_id FROM fund WHERE number = '102'").fetchone()[0]
    invoice(conn, ("6250.00", F101), ("6250.00", other, TEMP), ("10.00",))
    got = [t for _, t in texts(conn, pid)]
    assert "101 Scholarship Fund has no restriction tag in Campfire, but the pledge says temporarily restricted." in got
    assert "102 Faculty Chair Fund is on the invoice but not on the pledge." in got
    assert "A $10.00 line has no fund tag in Campfire." in got
    invoice(conn, ("6250.00", F101, TEMP), ("6250.00", F105, TEMP))
    conn.execute("UPDATE campfire_invoice SET invoice_date = '2026-12-02' WHERE id = %s", (INV,))
    assert texts(conn, pid) == [("schedule", "No payment on the pledge's schedule is dated 2026-12-02 for $12,500.00.")]


def test_a_contract_per_fund_is_compared_as_one_bill(pledge):
    conn, web, pid, funds, _ = pledge
    payment(conn)
    conn.execute("UPDATE campfire_invoice SET total_amount = 6250 WHERE id = %s", (INV,))
    conn.execute("INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, invoice_number, invoice_date, total_amount, "
                 "status) VALUES (9, 46933, 25372277, 16502, 'INV-9', '2026-12-01', 6250, 'sent')")
    invoice(conn, ("6250.00", F101, TEMP))
    invoice(conn, ("6250.00", F105, TEMP), iid=9)
    assert texts(conn, pid) == []


def test_lines_are_kept_from_the_read_and_a_retag_counts_as_a_change(pledge):
    conn, *_ = pledge
    inv = {"id": 7, "revenue_contract": 16502, "invoice_date": "2026-12-01", "total_amount": "5", "status": "sent",
           "lines": [{"amount": "5.00", "tags": [{"id": TEMP, "name": "x"}, {"id": F101}], "tag_ids": [TEMP, F101]}]}
    pledge_invoices.save(conn, 46933, 25372277, [inv], {})
    before = pledge_invoices.known(conn, 46933, 25372277)
    assert conn.execute("SELECT lines FROM campfire_invoice WHERE id = 7").fetchone()[0] == [
        {"amount": "5.00", "tags": sorted([TEMP, F101])}]
    inv["lines"][0]["tags"][0]["id"] = PERM
    pledge_invoices.save(conn, 46933, 25372277, [inv], {})
    assert pledge_invoices.known(conn, 46933, 25372277) != before
