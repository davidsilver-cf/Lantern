"""Creating Lantern's GL accounts in Campfire, and the 5-digit defaults."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import psycopg
import pytest

from app import coa
from app.campfire import CampfireClient
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS coa_test CASCADE")
        c.execute("CREATE SCHEMA coa_test")
        c.execute("SET search_path TO coa_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA coa_test CASCADE")


class FakeCoa:
    def __init__(self, existing=(), fail=()):
        self.accounts = [{"id": 900 + i, "number": n, "name": f"Theirs {n}"} for i, n in enumerate(existing)]
        self.accounts.append({"id": 1680489, "number": None, "name": "Realized Gain/Loss"})
        self.fail, self.posted = set(fail), []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            # Two pages, to follow `next`.
            if "offset=1" in str(request.url):
                return httpx.Response(200, json={"count": len(self.accounts), "next": None, "results": self.accounts[1:]})
            return httpx.Response(200, json={"count": len(self.accounts),
                                             "next": "https://api.meetcampfire.com/coa/api/account?limit=1&offset=1",
                                             "results": self.accounts[:1]})
        body = json.loads(request.content)
        if body["number"] in self.fail:
            return httpx.Response(400, json={"number": ["bad"]})
        self.posted.append(body)
        return httpx.Response(201, json={"id": 5000 + len(self.posted), **body})


def client(fake):
    return CampfireClient(httpx.Client(transport=httpx.MockTransport(fake.handler)), lambda force: "tok")


def test_defaults_are_five_digits(conn):
    numbers = [r[0] for r in conn.execute("SELECT number FROM account_role WHERE number IS NOT NULL")]
    assert numbers and all(len(n) == 5 for n in numbers)


def test_old_six_digit_default_moves_but_a_custom_number_stays(conn):
    conn.execute("UPDATE account_role SET number = '101000' WHERE role = 'cash'")
    conn.execute("UPDATE account_role SET number = '41234' WHERE role = 'contributions'")
    seed(conn)
    got = dict(conn.execute("SELECT role, number FROM account_role WHERE role IN ('cash', 'contributions')"))
    assert got == {"cash": "10100", "contributions": "41234"}


def test_push_creates_missing_links_existing_and_skips_unnumbered(conn):
    fake = FakeCoa(existing=["10100"])
    out = {o.number or o.used_for: o for o in coa.push(conn, client(fake))}
    assert out["10100"].action == "exists" and out["10100"].campfire_id == 900
    assert out["41000"].action == "created"
    assert out["Realized gain/loss"].action == "skipped"
    assert "21500" not in out  # DAF payable waits for DAFs
    posted = {p["number"]: p for p in fake.posted}
    assert "10100" not in posted
    assert posted["14000"]["account_type"] == "ASSET" and posted["14000"]["account_cashflow_classification"] == "INVESTING"
    assert posted["41000"]["account_subtype"] == "INCOME"
    ids = dict(conn.execute("SELECT role, campfire_account_id FROM account_role WHERE role IN ('cash', 'contributions')"))
    assert ids["cash"] == 900 and ids["contributions"] > 5000


def test_push_includes_pool_overrides_and_reports_failures(conn):
    conn.execute("INSERT INTO pool_account (pool_id, role, number, name) VALUES (1, 'investments', '14010', 'Inv - Pool 1')")
    fake = FakeCoa(fail=["51000"])
    out = {o.number: o for o in coa.push(conn, client(fake))}
    assert out["14010"].action == "created" and "Pool 1" in out["14010"].used_for
    assert out["51000"].action == "failed" and "400" in out["51000"].detail


def test_push_again_creates_nothing_new(conn):
    fake = FakeCoa()
    coa.push(conn, client(fake))
    fake.accounts += [{"id": 5000 + i, "number": p["number"], "name": p["name"]} for i, p in enumerate(fake.posted)]
    n = len(fake.posted)
    assert all(o.action in ("exists", "skipped") for o in coa.push(conn, client(fake)))
    assert len(fake.posted) == n
