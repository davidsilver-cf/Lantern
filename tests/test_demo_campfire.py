"""Demo data in Campfire, beside real gifts in Pool 1 (Dave, 2027-01-01)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import httpx
import pytest

from app import allocations, demo, demo_campfire, journals, main, staff
from app.campfire import CampfireClient
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_journals import CAMPFIRE_ACCOUNTS

pytestmark = needs_db
ACCOUNTS = CAMPFIRE_ACCOUNTS + [{"id": 10 + i, "number": n, "status": "ACTIVE"}
                                for i, n in enumerate(("41000", "53000", "31000", "32000", "33000"))]


class Campfire:
    """A stand-in that keeps what it's sent."""

    def __init__(self):
        self.entries, self.customers, self.deleted, self.next, self.silent = {}, {}, [], 100, False

    def __call__(self, request):
        path, self.next = request.url.path, self.next + 1
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/delete"):
            kind = self.entries if "journal_entry" in path else self.customers
            kind.pop(int(path.split("/")[-2]))
            return httpx.Response(204 if kind is self.entries else 202)
        if path == journals.JE_PATH and request.method == "GET":
            day = request.url.params["start_date"]
            return httpx.Response(200, json={"next": None, "results": [
                {"id": i, "ref_number": e["ref_number"]} for i, e in self.entries.items() if e["date"] == day]})
        if path == journals.JE_PATH:
            self.entries[self.next] = body
            if self.silent:
                raise httpx.ReadTimeout("no answer")
            return httpx.Response(201, json={"id": self.next})
        if request.method == "GET":
            return httpx.Response(200, json={"next": None, "results": [
                {"id": i, "name": c["name"], "vendor_type": "customer"} for i, c in self.customers.items()]})
        self.customers[self.next] = body
        return httpx.Response(201, json={"id": self.next, "name": body["name"]})

    def balance(self, account=1):
        return sum(D(t.get("debit_amount_native", 0)) - D(t.get("credit_amount_native", 0))
                   for e in self.entries.values() for t in e["transactions"] if t["account"] == account)


@pytest.fixture
def world(app_client, monkeypatch):  # noqa: F811
    """A real $6,250 gift invested December 31, demo data loaded beside it, and a stand-in Campfire."""
    conn, web = app_client
    pool = conn.execute("SELECT id FROM pool WHERE name = 'Pool 1'").fetchone()[0]
    fund = conn.execute("SELECT id FROM fund WHERE number = '101'").fetchone()[0]
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Silver', 555) RETURNING id").fetchone()[0]
    gid = staff.save_donation(conn, donor_id=donor, lines=[(fund, D(6250))], pledge_id=None, when=date(2026, 12, 1),
                              method="check", reference=None, classes={fund: "permanent"}, restriction_note=None,
                              mixes={fund: allocations.all_mixes(conn)[fund]}, custom=False)
    conn.execute("INSERT INTO gift_transfer (donation_id, invested_on, status) VALUES (%s, '2026-12-31', 'posted')", (gid,))
    demo.load(conn, date(2027, 1, 1))
    cf = Campfire()
    client = CampfireClient(httpx.Client(transport=httpx.MockTransport(cf)), lambda force: "tok")
    monkeypatch.setattr(staff, "connected_tenant_entity", lambda c: (46933, 66745))
    monkeypatch.setattr(staff.coa, "fetch_all", lambda c: ACCOUNTS)
    monkeypatch.setattr(main, "campfire_client", lambda tenant: client)
    return conn, web, cf, client, pool, fund, donor


def last(conn, pool):
    return staff.latest_valuation(conn, pool)


def test_demo_entries_bring_campfire_to_lanterns_value_by_donor(world):
    conn, web, cf, client, pool, *_ = world
    page = web.get("/demo/campfire").text
    assert "Matches the entries" in page and not cf.entries
    web.post("/demo/campfire/post")
    assert cf.balance() == last(conn, pool)["market_value"]
    first = min(cf.entries.values(), key=lambda e: e["date"])
    assert first["date"] == "2023-12-31" and "custom_field_endowment_process" not in first
    assert {t["account"] for t in first["transactions"]} == {1, 13, 14}  # investments; temporary and perpetual net assets
    gifts = [e for e in cf.entries.values() if e["ref_number"].split("-")[1] == "gift"]
    assert len(gifts) == conn.execute("SELECT count(*) FROM gift WHERE demo AND gift_date > '2023-12-31'").fetchone()[0]
    assert len(cf.customers) == 10 and all(c["name"].endswith(" (Demo)") and "email" not in c for c in cf.customers.values())
    assert all(t["vendor"] in cf.customers for e in gifts for t in e["transactions"])
    count = len(cf.entries)
    web.post("/demo/campfire/post")
    assert len(cf.entries) == count  # nothing twice
    assert f"All {count} entries are in Campfire" in web.get("/demo/campfire?finished=post").text


def test_real_gift_shares_in_the_next_valuation_which_waits_for_the_demo_entries(world):
    conn, web, cf, client, pool, fund, donor = world
    before = last(conn, pool)
    assert before["period_end"] == date(2026, 11, 30)
    value = (before["market_value"] + 6250) * D("1.02")
    row = staff.one(conn, "SELECT * FROM pool WHERE id = %s", (pool,))
    result, _ = staff.compute_valuation(conn, row, date(2026, 12, 31), value.quantize(D("0.01")))
    vid = staff.save_valuation(conn, pool, date(2026, 12, 31), "monthly", value.quantize(D("0.01")), result, None)
    assert result.contributions == D(6250)
    assert abs(next(a for a in result.allocations if a.fund_id == fund).units_new - 6250 / before["unit_value"]) < D("0.001")
    assert "$6,375.00" in web.get(f"/pools/{pool}/valuations/{vid}").text  # the donor's 2%
    assert "Post the demo data first" in web.post(f"/pools/{pool}/valuations/{vid}/post").text and not cf.entries
    demo_campfire.post(conn, client, ACCOUNTS, 46933, 66745)
    assert demo_campfire.waiting(conn, pool) is None
    journals.post(conn, client, vid, ACCOUNTS, 66745)
    assert cf.balance() + 6250 == last(conn, pool)["market_value"]  # 6,250: the gift's own entry, posted before


def test_works_in_parts_and_finds_an_unanswered_entry(world, monkeypatch):
    conn, web, cf, client, *_ = world
    assert demo_campfire.post(conn, client, ACCOUNTS, 46933, 66745, budget=-1) == (None, True)
    cf.silent = True
    problem, more = demo_campfire.post(conn, client, ACCOUNTS, 46933, 66745)
    assert "didn't answer" in problem and more and len(cf.entries) == 1
    cf.silent = False
    assert "Wait two minutes" in demo_campfire.post(conn, client, ACCOUNTS, 46933, 66745)[0]
    conn.execute("UPDATE valuation_journal SET posted_at = now() - interval '3 minutes'")
    assert demo_campfire.post(conn, client, ACCOUNTS, 46933, 66745) == (None, False)
    refs = [e["ref_number"] for e in cf.entries.values()]
    assert len(refs) == len(set(refs)) == demo_campfire.summary(demo_campfire.months(conn))["total"]
    assert len(cf.customers) == 10


def test_remove_takes_everything_out_then_clear_and_reload_work(world):
    conn, web, cf, client, pool, fund, donor = world
    web.post("/demo/campfire/post")
    with pytest.raises(demo.DemoError, match="Remove it there first"):
        demo.clear(conn)
    web.post("/demo/campfire/remove")
    assert not cf.entries and not cf.customers
    demo.clear(conn)
    assert conn.execute("SELECT id FROM donor").fetchall() == [(donor,)]  # the real one stays
    demo.load(conn, date(2027, 1, 1))


def test_missing_account_stops_before_customers_are_made(world):
    conn, web, cf, client, *_ = world
    with pytest.raises(journals.JournalError, match="53000"):
        demo_campfire.post(conn, client, [a for a in ACCOUNTS if a["number"] != "53000"], 46933, 66745)
    assert not cf.customers


def test_demo_data_cant_load_around_older_money(world):
    conn, *_ = world
    demo.clear(conn)
    conn.execute("UPDATE gift_transfer SET invested_on = '2022-01-10'")
    with pytest.raises(demo.DemoError, match="before the demo months"):
        demo.load(conn, date(2027, 1, 1))
