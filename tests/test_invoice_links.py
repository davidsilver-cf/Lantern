"""Billing schedule rows and the donor page link to Campfire invoices and contracts (Dave, 2026-12-31)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx

from app import pledge_contracts as pc
from app import pledge_invoices as pi
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_contracts import make_pledge

INVOICE = "https://app.meetcampfire.com/v2/accounting/invoices/"
CONTRACT = "https://app.meetcampfire.com/v2/revenue/contracts/16502"


def inst(seq, day, amount):
    return {"seq": seq, "due_date": day, "amount": Decimal(amount)}


def inv(id, day, amount):
    return {"id": id, "invoice_date": day, "total_amount": Decimal(amount)}


D1, D2 = date(2026, 12, 1), date(2027, 3, 1)


def test_only_a_clear_match_pairs():
    sched = [inst(1, D1, "100"), inst(2, D2, "100")]
    matched, left = pi.match_schedule(sched, [inv(9, D1, "100")])
    assert {k: [i["id"] for i in v] for k, v in matched.items()} == {1: [9]} and left == []
    for wrong in (inv(9, D1, "50"), inv(9, date(2026, 12, 2), "100")):  # another amount, another day
        assert pi.match_schedule(sched, [wrong]) == ({}, [wrong])
    # one invoice per fund on the same day adds up to the payment
    matched, left = pi.match_schedule(sched, [inv(1, D2, "60"), inv(2, D2, "40")])
    assert [i["id"] for i in matched[2]] == [1, 2] and left == []
    # two payments due the same day: which one an invoice bills is a guess
    twice = [inst(1, D1, "100"), inst(2, D1, "100")]
    assert pi.match_schedule(twice, [inv(9, D1, "100")])[0] == {}


def campfire(monkeypatch, amount="100.00", status="past_due"):
    from app import main, staff

    class Client:
        def get(self, path, params=None):
            assert path == pi.INVOICE_PATH and params["client"] == 25372277
            return httpx.Response(200, json={"next": None, "results": [
                {"id": 32081983, "invoice_number": "INV-0000003", "revenue_contract": 16502,
                 "revenue_contract_number": "CTR-0000002", "revenue_contract_name": "Silver", "status": status,
                 "invoice_date": "2026-12-22", "due_date": "2026-12-22", "total_amount": amount,
                 "amount_paid": "0.00", "amount_due": amount}]})

    monkeypatch.setattr(main, "campfire_client", lambda tenant: Client())
    monkeypatch.setattr(staff, "campfire_tenant", lambda conn: 46933)


@needs_db
def test_schedule_and_donor_page_link_to_campfire(app_client, monkeypatch):  # noqa: F811
    conn, web = app_client
    pid = make_pledge(conn)
    donor = conn.execute("SELECT donor_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0]
    assert "<th>Invoice</th>" not in web.get(f"/pledges/{pid}").text.split('id="schedule"')[1].split("</table>")[0]
    pc.link(conn, pid, CONTRACT)
    campfire(monkeypatch)
    page = web.post(f"/donors/{donor}/campfire-refresh").text  # follows back to the donor page
    assert "Read 1 contract invoice from Campfire." in page
    panel = page.split('id="campfire"')[1].split("<h2>Allocations</h2>")[0]
    assert f'href="{INVOICE}32081983"' in panel and f'href="{CONTRACT}"' in panel
    assert "CTR-0000002" in panel and f'href="/pledges/{pid}"' in panel and "Past due" in panel
    schedule = web.get(f"/pledges/{pid}").text.split('id="schedule"')[1].split("</table>")[0]
    assert schedule.count(INVOICE) == 1 and "INV-0000003" in schedule


@needs_db
def test_invoice_that_fits_no_payment_is_named_not_linked(app_client, monkeypatch):  # noqa: F811
    conn, web = app_client
    pid = make_pledge(conn)
    pc.link(conn, pid, CONTRACT)
    campfire(monkeypatch, amount="37.50")
    page = web.post(f"/pledges/{pid}/campfire-refresh").text.split('id="schedule"')[1]
    assert INVOICE not in page.split("</table>")[0]
    assert "INV-0000003" in page.split("Where the money goes")[0] and "edit the pledge" in page


@needs_db
def test_donor_contracts_leave_out_other_donors_and_voided(app_client, monkeypatch):  # noqa: F811
    conn, web = app_client
    pid = make_pledge(conn)
    donor = conn.execute("SELECT donor_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0]
    pc.link(conn, pid, "CTR-0000002")  # only a number so far
    cf = pi.for_donor(conn, donor, 25372277)
    assert [(c["id"], c["label"]) for c in cf["contracts"]] == [(None, "CTR-0000002")] and cf["invoices"] == []
    conn.execute("INSERT INTO campfire_invoice (id, tenant_id, client_id, revenue_contract, status) "
                 "VALUES (1, 46933, 25372277, 5, 'voided'), (2, 46933, 777, 6, 'open')")
    assert pi.for_donor(conn, donor, 25372277)["invoices"] == []
    assert pi.for_donor(conn, donor, None)["invoices"] == []
    assert web.get(f"/donors/{donor}").status_code == 200
