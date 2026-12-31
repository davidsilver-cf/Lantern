"""Editing and deleting a saved pledge, and changing or removing its Campfire contract (Dave, 2026-12-31)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest

from app import pledge_contracts as pc
from app import pledge_edit, pledge_split
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_contracts import FakeClient, make_pledge

pytestmark = needs_db
TWO_YEARS = {"pledge_date": "2026-11-15", "first_due": "2026-12-01", "total_amount": "100,000", "installments": "8",
             "frequency": "quarterly", "discount_rate": "5", "rate_note": "", "restriction": "keep",
             "allocation_id": "keep", "action": "save"}


@pytest.fixture
def pledge(app_client):  # noqa: F811
    """Dave's: $100,000 in one year, split between two funds, linked to its hand-made contract."""
    conn, web = app_client
    web.follow_redirects = False
    pid = make_pledge(conn, total="100000.00", n=4, freq="quarterly")
    conn.execute("DELETE FROM pledge_rate")
    conn.execute("INSERT INTO pledge_rate VALUES (1, 0), (NULL, 0.05)")
    funds = [r[0] for r in conn.execute("SELECT id FROM fund WHERE number IN ('101', '105') ORDER BY number").fetchall()]
    pledge_split.save(conn, pid, [(f, Decimal(50)) for f in funds], None, {f: "temporary" for f in funds})
    pc.link(conn, pid, "https://app.meetcampfire.com/revenue/contracts/16502/invoices?page=2")
    return conn, web, pid, funds


def get(conn, pid, cols):
    return conn.execute(f"SELECT {cols} FROM pledge WHERE id = %s", (pid,)).fetchone()


def test_edit_a_linked_pledge_to_two_years(pledge):
    conn, web, pid, funds = pledge
    page = web.get(f"/pledges/{pid}/edit").text
    assert "Edit pledge" in page and "As it is on the pledge" in page and "billed by contract 16502" in page
    preview = web.post(f"/pledges/{pid}/edit", data={**TWO_YEARS, "action": "preview"})
    assert "Save changes" in preview.text and "2028-09-01" in preview.text
    assert get(conn, pid, "installments") == (4,)  # a preview saves nothing
    r = web.post(f"/pledges/{pid}/edit", data=TWO_YEARS)
    assert r.status_code == 303, r.text
    sched = conn.execute("SELECT due_date, amount FROM pledge_installment WHERE pledge_id = %s ORDER BY seq", (pid,)).fetchall()
    assert len(sched) == 8 and sched[0] == (date(2026, 12, 1), Decimal("12500.00")) and sched[-1][0] == date(2028, 9, 1)
    pv, rate, source, contract = get(conn, pid, "present_value, discount_rate, rate_source, campfire_contract_id")
    assert Decimal(90000) < pv < Decimal(100000) and rate == Decimal("0.05") and source == "table" and contract == 16502
    assert {(f["fund_id"], f["restriction"]) for f in pledge_split.funds(conn, pid)} == {(f, "temporary") for f in funds}
    assert "Pledge updated." in web.get(r.headers["location"]).text


def test_rate_stays_when_the_length_does_and_needs_a_reason_otherwise(pledge):
    conn, web, pid, _ = pledge
    web.post(f"/pledges/{pid}/edit", data=TWO_YEARS)
    conn.execute("UPDATE pledge_rate SET rate = 0.07 WHERE up_to_years IS NULL")
    assert web.post(f"/pledges/{pid}/edit", data={**TWO_YEARS, "total_amount": "120000"}).status_code == 303
    assert get(conn, pid, "total_amount, discount_rate, rate_source") == (Decimal(120000), Decimal("0.05"), "table")
    longer = web.post(f"/pledges/{pid}/edit", data={**TWO_YEARS, "installments": "12"})
    assert longer.status_code == 400 and "Say why" in longer.text


def test_changing_funds_keeps_one_contract_and_the_restriction(pledge):
    conn, web, pid, funds = pledge
    perpetual = conn.execute("SELECT id FROM fund WHERE restriction = 'permanent' AND NOT id = ANY(%s) LIMIT 1", (funds,)).fetchone()[0]
    assert web.post(f"/pledges/{pid}/edit", data={**TWO_YEARS, "allocation_id": "", "fund_id": str(perpetual)}).status_code == 303
    p = pc.load(conn, pid)
    assert p["made"] == {perpetual: 16502} and pc.old_contracts(p) == []
    assert p["funds"][0]["restriction"] == "temporary"


def test_edit_and_delete_respect_payments_and_the_posted_journal(pledge):
    conn, web, pid, funds = pledge
    donor = get(conn, pid, "donor_id")[0]
    conn.execute("INSERT INTO gift (donor_id, fund_id, pledge_id, gift_date, amount, method) "
                 "VALUES (%s, %s, %s, '2026-12-22', 12500, 'check')", (donor, funds[0], pid))
    low = web.post(f"/pledges/{pid}/edit", data={**TWO_YEARS, "total_amount": "10000"})
    assert low.status_code == 400 and "already paid" in low.text
    assert get(conn, pid, "installments") == (4,)
    assert "1%20payment" in web.post(f"/pledges/{pid}/delete").headers["location"]
    conn.execute("INSERT INTO pledge_journal (pledge_id, status, campfire_je_id) VALUES (%s, 'posted', 77)", (pid,))
    assert "JE%2077" in web.get(f"/pledges/{pid}/edit").headers["location"]
    refused = web.post(f"/pledges/{pid}/edit", data=TWO_YEARS)
    assert refused.status_code == 400 and "JE 77" in refused.text and get(conn, pid, "installments") == (4,)
    assert "JE%2077" in web.post(f"/pledges/{pid}/delete").headers["location"]
    page = web.get(f"/pledges/{pid}").text
    assert "Edit pledge" not in page and "Delete pledge" not in page


def test_delete_says_the_contract_is_still_in_campfire(pledge):
    conn, web, pid, _ = pledge
    r = web.post(f"/pledges/{pid}/delete")
    assert get(conn, pid, "id") is None
    assert "Contract 16502 is still in Campfire" in web.get(r.headers["location"]).text


def test_change_then_remove_the_contract(pledge):
    conn, web, pid, _ = pledge
    assert "Change or remove the contract" in web.get(f"/pledges/{pid}").text
    conn.execute("UPDATE pledge SET campfire_activation_note = 'old' WHERE id = %s", (pid,))
    web.post(f"/pledges/{pid}/contract", data={"contract": "16600"})
    assert get(conn, pid, "campfire_contract_id, campfire_activation_note") == (16600, None)
    assert "cf_error" in web.post(f"/pledges/{pid}/contract", data={"contract": "the new one"}).headers["location"]
    assert get(conn, pid, "campfire_contract_id") == (16600,)  # a typo no longer unlinks it
    r = web.post(f"/pledges/{pid}/contract/remove")
    page = web.get(r.headers["location"]).text
    assert "Contract 16600 is still in Campfire" in page
    assert "Set up in Campfire by hand" in page and "Save name" in page and "Create contract in Campfire" in page
    assert pc.linked(pc.load(conn, pid)) == []


def test_creating_again_when_campfire_still_has_the_contract(pledge):
    conn, _, pid, _ = pledge
    pc.unlink(conn, pid)

    class Duplicate(FakeClient):
        def post(self, path, json=None):
            return httpx.Response(400, json={"custom_contract_id": ["must be unique"]})

    with pytest.raises(pc.ContractError, match="already has a contract made from this pledge"):
        pc.create(conn, Duplicate(), pid, 1)


def test_a_new_fund_takes_its_own_restriction_when_the_pledge_had_none_of_its_own(pledge):
    conn, _, pid, funds = pledge
    own = {f: conn.execute("SELECT restriction FROM fund WHERE id = %s", (f,)).fetchone()[0] for f in funds}
    pledge_split.save(conn, pid, [(f, Decimal(50)) for f in funds], None, own)
    other, restriction = conn.execute("SELECT id, restriction FROM fund WHERE NOT id = ANY(%s) LIMIT 1", (funds,)).fetchone()
    assert pledge_edit.kept_classes(conn, pid, [funds[0], other]) == {funds[0]: own[funds[0]], other: restriction}
