"""Valuation journals: one entry per type, a balanced pair of lines per fund, posted once."""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest

from app import journals
from app.campfire import CampfireClient
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()

CAMPFIRE_ACCOUNTS = [
    {"id": 1, "number": "14000", "status": "ACTIVE"}, {"id": 2, "number": "42000", "status": "ACTIVE"},
    {"id": 3, "number": "51000", "status": "ACTIVE"}, {"id": 4, "number": "52000", "status": "ACTIVE"},
    {"id": 5, "number": None, "account_subtype": "REALIZED_GAIN_LOSS", "status": "ACTIVE"},
    {"id": 6, "number": None, "account_subtype": "UNREALIZED_GAIN_LOSS", "status": "ACTIVE"},
]


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS je_test CASCADE")
        c.execute("CREATE SCHEMA je_test")
        c.execute("SET search_path TO je_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA je_test CASCADE")


def fund(conn, number):
    return conn.execute("SELECT id FROM fund WHERE number = %s", (number,)).fetchone()[0]


@pytest.fixture
def valuation(conn):
    vid = conn.execute("""
        INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value, contributions,
            distributions, net_flows, unrealized_gl, gain, income, realized_gl, management_fee, other_fees)
        VALUES (1, '2026-11-30', 'monthly', 1000, 900, 0, 0, 0, 100, 100, 10, -5, 3, 0) RETURNING id
    """).fetchone()[0]
    for number, inc, real, unreal, mfee in [("101", "6.004", "-3", "60", "2"), ("102", "4", "-2", "40", "1")]:
        conn.execute("""
            INSERT INTO pool_allocation (valuation_id, fund_id, opening_balance, contributions, distributions,
                unrealized_gl, management_fee, other_fees, units_begin, units_new, units, ownership, gain,
                closing_balance, income, realized_gl)
            VALUES (%s, %s, 0, 0, 0, %s, %s, 0, 0, 0, 0, 0, 0, 0, %s, %s)
        """, (vid, fund(conn, number), unreal, mfee, inc, real))
    return vid


def test_one_entry_per_type_each_balanced(conn, valuation):
    entries = {e.process: e for e in journals.build_entries(conn, valuation)}
    assert set(entries) == {"income", "realized_gl", "unrealized_gl", "management_fee"}  # other fees are zero
    for e in entries.values():
        assert sum(l.debit for l in e.lines) == sum(l.credit for l in e.lines)
        assert e.execution_id == f"valuation-{valuation}"
    inc = entries["income"]
    assert inc.total == Decimal("10.00")
    assert [(l.role, l.debit > 0) for l in inc.lines[:2]] == [("investments", True), ("investment_income", False)]


def test_loss_swaps_sides_and_fees_credit_investments(conn, valuation):
    entries = {e.process: e for e in journals.build_entries(conn, valuation)}
    real = entries["realized_gl"].lines
    assert real[0].role == "realized_gl" and real[0].debit == Decimal("3.00")
    assert real[1].role == "investments" and real[1].credit == Decimal("3.00")
    fee = entries["management_fee"].lines
    assert fee[0].role == "mgmt_fees" and fee[0].debit and fee[1].role == "investments" and fee[1].credit


def test_lines_carry_fund_pool_restriction_and_activity_tags(conn, valuation):
    unreal = next(e for e in journals.build_entries(conn, valuation) if e.process == "unrealized_gl")
    # fund 101 tag, Pool 1 tag, perpetual restriction tag, Unrealized G/L activity tag
    assert unreal.lines[0].tags == [1489182, 1489170, 1492603, 1489177]


class FakeCampfire:
    def __init__(self, fail=()):
        self.posted, self.fail = [], set(fail)

    def handler(self, request):
        body = json.loads(request.content)
        if body["custom_field_endowment_process"] in self.fail:
            return httpx.Response(400, json={"detail": "nope"})
        self.posted.append(body)
        return httpx.Response(201, json={"id": 7000 + len(self.posted)})


def client(fake):
    return CampfireClient(httpx.Client(transport=httpx.MockTransport(fake.handler)), lambda force: "tok")


def test_post_sends_each_type_once_with_fields(conn, valuation):
    fake = FakeCampfire()
    out = journals.post(conn, client(fake), valuation, CAMPFIRE_ACCOUNTS, 66745)
    assert all(e.status == "posted" for e in out) and len(fake.posted) == 4
    body = next(b for b in fake.posted if b["custom_field_endowment_process"] == "Unrealized G/L")
    assert body["custom_field_endowment_execution_id"] == f"valuation-{valuation}"
    assert body["entity"] == 66745 and body["date"] == "2026-11-30"
    accounts = {t["account"] for t in body["transactions"]}
    assert accounts == {1, 6}  # investments and the unnumbered unrealized account
    # Posting again sends nothing.
    journals.post(conn, client(fake), valuation, CAMPFIRE_ACCOUNTS, 66745)
    assert len(fake.posted) == 4


def test_refused_type_can_be_retried_and_stuck_one_blocks(conn, valuation):
    fake = FakeCampfire(fail={"Income"})
    out = {e.process: e for e in journals.post(conn, client(fake), valuation, CAMPFIRE_ACCOUNTS, 66745)}
    assert out["income"].status == "failed" and "400" in out["income"].error
    fake.fail.clear()
    out = {e.process: e for e in journals.post(conn, client(fake), valuation, CAMPFIRE_ACCOUNTS, 66745)}
    assert out["income"].status == "posted" and len(fake.posted) == 4


def test_missing_account_stops_before_anything_posts(conn, valuation):
    fake = FakeCampfire()
    with pytest.raises(journals.JournalError, match="42000"):
        journals.post(conn, client(fake), valuation, [a for a in CAMPFIRE_ACCOUNTS if a["id"] != 2], 66745)
    assert fake.posted == []
    assert conn.execute("SELECT count(*) FROM valuation_journal").fetchone()[0] == 0
