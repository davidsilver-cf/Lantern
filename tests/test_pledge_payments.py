"""A paid pledge invoice, recorded on the pledge and moved into the pools (Dave, 2026-12-31)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import httpx
import pytest

from app import allocations, gift_journals, pledge_contracts, pledge_payments, pledge_split, restrictions, staff
from app.campfire import CampfireClient
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_contracts import make_pledge

pytestmark = needs_db
ACCOUNTS = [{"id": i, "number": n, "status": "ACTIVE"} for i, n in
            ((10, "10100"), (12, "12100"), (14, "14000"), (15, "14300"))]
F101, F105, POOL1, POOL3, TEMP = 1489182, 1489186, 1489170, 1489172, 1492602


def campfire(answer=None):
    posted = []

    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        posted.append(json.loads(request.content))
        return answer or httpx.Response(201, json={"id": 9000 + len(posted)})
    return posted, CampfireClient(httpx.Client(transport=httpx.MockTransport(handler)), lambda force: "tok")


def payment(conn, pid=71, amount="12500", voided=None, kind="MANUAL_TRANSACTION", invoice=32081983, day="2026-12-01"):
    conn.execute("""INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, invoice_number, invoice_date,
                    total_amount, amount_paid, status) VALUES (%s, 46933, 25372277, 16502, 'INV-0000003', '2026-12-01',
                    12500, 12500, 'paid') ON CONFLICT DO NOTHING""", (invoice,))
    conn.execute("""INSERT INTO campfire_invoice_payment (id, invoice_id, amount, payment_date, payment_type, voided_date)
                    VALUES (%s, %s, %s, %s, %s, %s)""", (pid, invoice, amount, day, kind, voided))


@pytest.fixture
def pledge(app_client):  # noqa: F811
    """Dave's: $100,000, eight payments, half to 101 (split over two pools) and half to 105, paid once."""
    conn, web = app_client
    web.follow_redirects = False
    pid = make_pledge(conn, total="100000.00", n=8, freq="quarterly")
    funds = [r[0] for r in conn.execute("SELECT id FROM fund WHERE number IN ('101', '105') ORDER BY number").fetchall()]
    pools = dict(conn.execute("SELECT name, id FROM pool").fetchall())
    allocations.set_fund_mix(conn, funds[0], {pools["Pool 1"]: D(60), pools["Pool 3"]: D(40)})
    allocations.set_fund_mix(conn, funds[1], {pools["Pool 1"]: D(100)})
    pledge_split.save(conn, pid, [(f, D(50)) for f in funds], None, {f: "temporary" for f in funds})
    pledge_contracts.link(conn, pid, "https://app.meetcampfire.com/v2/revenue/contracts/16502")
    return conn, web, pid, funds, pools


def by_hand(conn, web, pid, funds, amounts=("6250", "6250"), day="2026-12-01"):
    donor = conn.execute("SELECT donor_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0]
    r = web.post("/gifts/new", data={"donor_id": donor, "gift_date": day, "method": "check", "pledge_id": pid,
                                     "fund_id": funds, "amount": list(amounts)})
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/")[2])


def invest(conn, donation, client, day=date(2026, 12, 31)):
    return gift_journals.post_transfer(conn, client, donation, ACCOUNTS, 66745, day)


def test_record_from_the_paid_invoice_once(pledge):
    conn, web, pid, funds, _ = pledge
    payment(conn)
    page = web.get(f"/pledges/{pid}").text
    assert "Campfire received $12,500.00" in page and "Record this payment" in page
    r = web.post(f"/pledges/{pid}/payments/71")
    assert r.status_code == 303 and r.headers["location"].endswith("/receipt#transfer")
    gifts = staff.rows(conn, "SELECT * FROM gift ORDER BY id")
    assert [(g["fund_id"], g["amount"], g["gift_date"], g["restriction"], g["reference"], g["method"]) for g in gifts] == [
        (f, D("6250.00"), date(2026, 12, 1), "temporary", "INV-0000003", "invoice") for f in funds]
    assert conn.execute("SELECT count(DISTINCT receipt_number) FROM gift").fetchone()[0] == 1
    assert [a for a, in conn.execute("SELECT amount FROM gift_pool ORDER BY gift_id, amount DESC").fetchall()] == [
        D("3750.00"), D("2500.00"), D("6250.00")]
    again = web.post(f"/pledges/{pid}/payments/71", data={"another": "1"})
    assert "already+recorded" in again.headers["location"].replace("%20", "+")
    assert conn.execute("SELECT count(*) FROM gift").fetchone()[0] == 2
    page = web.get(f"/pledges/{pid}").text
    assert "Record this payment" not in page and "Move into investments" in page
    for path in (f"/donors/{gifts[0]['donor_id']}", "/gifts", f"/funds/{funds[0]}",
                 f"/donors/{gifts[0]['donor_id']}/statement?year=2026"):
        assert "Paid by invoice" in web.get(path).text, path
    assert "Paid by invoice" not in web.get("/gifts/new").text


def test_payment_typed_by_hand_is_matched_not_added(pledge):
    conn, web, pid, funds, _ = pledge
    donation = by_hand(conn, web, pid, funds)
    posted, client = campfire()
    with pytest.raises(gift_journals.NotPostable, match="Match this"):
        invest(conn, donation, client)
    payment(conn)
    page = web.get(f"/pledges/{pid}").text
    assert "Match to R-2026-" in page and "a different payment" in page
    refused = web.post(f"/pledges/{pid}/payments/71")
    assert "by%20hand" in refused.headers["location"] and conn.execute("SELECT count(*) FROM gift").fetchone()[0] == 2
    assert web.post(f"/pledges/{pid}/payments/71", data={"match": str(donation)}).status_code == 303
    assert conn.execute("SELECT count(*) FROM gift").fetchone()[0] == 2
    assert invest(conn, donation, client).status == "posted" and len(posted) == 1
    payment(conn, 72)  # the next payment, same amount: the first one is taken, so nothing to match
    assert pledge_payments.received(conn, pid)[1]["matches"] == []


def test_the_entry_into_the_pools(pledge):
    conn, web, pid, funds, pools = pledge
    conn.execute("INSERT INTO pool_account (pool_id, role, number, name) VALUES (%s, 'investments', '14300', 'Pool 3 inv')",
                 (pools["Pool 3"],))
    payment(conn)
    donation = pledge_payments.record(conn, pid, 71)
    posted, client = campfire()
    e = invest(conn, donation, client)
    lines = [(l.account_number, l.debit - l.credit, set(l.tags) & {F101, F105, POOL1, POOL3, TEMP}) for l in e.lines]
    assert lines == [("14000", D("3750.00"), {F101, POOL1, TEMP}), ("14300", D("2500.00"), {F101, POOL3, TEMP}),
                     ("14000", D("6250.00"), {F105, POOL1, TEMP}),
                     ("10100", D("-12500.00"), set()), ("12100", D("12500.00"), set()),
                     ("12100", D("-6250.00"), {F101, TEMP}), ("12100", D("-6250.00"), {F105, TEMP})]
    for tag in (F101, F105, None):  # every fund balances, and so does what carries no fund
        assert sum(l.debit - l.credit for l in e.lines if (tag in l.tags if tag else not l.tags)) == 0
    assert not {"contributions", "suspense"} & {l.role for l in e.lines}
    body = posted[0]
    assert body["date"] == "2026-12-31" and body["ref_number"] == f"LGI{donation}"
    assert {t["vendor"] for t in body["transactions"]} == {25372277}
    assert invest(conn, donation, client).status == "posted" and len(posted) == 1  # a second click
    assert "gifts not posted yet" in web.get("/").text and "R-2026" not in web.get("/gifts?posted=no").text
    page = web.get(f"/gifts/{donation}/receipt").text
    assert "Invested 2026-12-31" in page and "Journal for Campfire" not in page and "INV-0000003" in page
    # the pledge can change for later payments; this one keeps what it was posted with
    restrictions.change_pledge(conn, pid, "permanent", "")
    assert {r for r, in conn.execute("SELECT restriction FROM gift").fetchall()} == {"temporary"}


def test_unrestricted_pledge_settles_the_time_restricted_receivable(pledge):
    conn, _, pid, funds, _ = pledge
    pledge_split.save(conn, pid, [(funds[0], D(100))], None, {funds[0]: "board"})
    payment(conn)
    e = gift_journals.build_transfer(conn, pledge_payments.record(conn, pid, 71))
    without = conn.execute("SELECT campfire_tag_id FROM restriction_tag WHERE restriction = 'board'").fetchone()[0]
    assert all(without in l.tags for l in e.lines if l.role == "investments")
    assert [TEMP in l.tags for l in e.lines if l.role == "pledge_receipts" and l.credit] == [True]


def test_what_cannot_be_recorded_or_invested(pledge):
    conn, web, pid, funds, _ = pledge
    payment(conn, 1, voided="2026-12-02")
    payment(conn, 2, kind="CREDIT_MEMO")
    assert pledge_payments.received(conn, pid) == []
    with pytest.raises(ValueError, match="any more"):
        pledge_payments.record(conn, pid, 1)
    payment(conn, 3)
    donation = pledge_payments.record(conn, pid, 3)
    conn.execute("UPDATE campfire_invoice_payment SET voided_date = '2026-12-05' WHERE id = 3")
    posted, client = campfire()
    with pytest.raises(gift_journals.NotPostable, match="no longer has"):
        invest(conn, donation, client)
    conn.execute("DELETE FROM campfire_invoice_payment WHERE id = 3")
    with pytest.raises(gift_journals.NotPostable, match="no longer has"):
        invest(conn, donation, client)
    payment(conn, 4, amount="90000")
    with pytest.raises(ValueError, match="only 87,500.00 is left"):
        pledge_payments.record(conn, pid, 4)
    assert posted == []


def test_no_answer_never_posts_twice(pledge):
    conn, web, pid, _, _ = pledge
    payment(conn)
    donation = pledge_payments.record(conn, pid, 71)
    with pytest.raises(gift_journals.JournalError, match="may or may not"):
        invest(conn, donation, campfire(httpx.ReadTimeout("slow"))[1])
    posted, client = campfire()
    assert invest(conn, donation, client).status == "posting" and posted == []
    assert "Check Campfire" in web.get(f"/pledges/{pid}").text
    web.post(f"/gifts/{donation}/invest/retry")
    with pytest.raises(gift_journals.JournalError, match="nothing was posted"):
        invest(conn, donation, campfire(httpx.ConnectError("down"))[1])
    assert invest(conn, donation, client).status == "posted" and len(posted) == 1


def test_warns_when_the_pool_is_already_valued(pledge):
    conn, web, pid, _, pools = pledge
    payment(conn)
    conn.execute("""INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value, contributions,
                    distributions, net_flows, unrealized_gl, gain) VALUES (%s, '2026-12-31', 'monthly', 0, 0, 0, 0, 0, 0, 0)""",
                 (pools["Pool 1"],))
    donation = pledge_payments.record(conn, pid, 71)
    assert "Pool 1 is already valued through 2026-12-31" in web.get(f"/gifts/{donation}/receipt").text
    posted, client = campfire()
    with pytest.raises(gift_journals.NotPostable, match="use a later date"):
        invest(conn, donation, client)
    assert posted == []
