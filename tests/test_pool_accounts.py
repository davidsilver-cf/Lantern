"""Per-pool GL accounts: overrides, fallback to the setup page, and validation."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from app import staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS pa_test CASCADE")
        c.execute("CREATE SCHEMA pa_test")
        c.execute("SET search_path TO pa_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA pa_test CASCADE")


def test_defaults_when_nothing_set(conn):
    accts = staff.pool_accounts(conn, 1)
    assert [a["role"] for a in accts] == staff.POOL_ACCOUNT_ROLES
    inv = accts[0]
    assert not inv["override"] and inv["number"] == "140000"


def test_override_and_fallback(conn):
    conn.execute("INSERT INTO pool_account VALUES (1, 'investments', '140100', 'Investments - Pool 1')")
    accts = {a["role"]: a for a in staff.pool_accounts(conn, 1)}
    assert accts["investments"]["override"] and accts["investments"]["number"] == "140100"
    assert not accts["investment_income"]["override"] and accts["investment_income"]["number"] == "420000"
    assert not staff.pool_accounts(conn, 2)[0]["override"]


def test_parse_blank_rows_mean_default(conn):
    assert staff.parse_pool_accounts({}, conn, 1) == {}
    got = staff.parse_pool_accounts({"acct_number_investments": "140100", "acct_name_investments": "Inv P1"}, conn, 1)
    assert got == {"investments": ("140100", "Inv P1")}


def test_same_number_as_own_default_is_fine(conn):
    got = staff.parse_pool_accounts({"acct_number_investments": "140000", "acct_name_investments": "Inv"}, conn, 1)
    assert got["investments"][0] == "140000"


@pytest.mark.parametrize("form, msg", [
    ({"acct_number_investments": "", "acct_name_investments": "x"}, "enter the account number"),
    ({"acct_number_investments": "14-01", "acct_name_investments": "x"}, "digits only"),
    ({"acct_number_investments": "140100", "acct_name_investments": ""}, "enter the account name"),
    ({"acct_number_investments": "420000", "acct_name_investments": "x"}, "already the Investment income account"),
    ({"acct_number_mgmt_fees": "510100", "acct_name_mgmt_fees": "a",
      "acct_number_other_fees": "510100", "acct_name_other_fees": "b"}, "same account number"),
])
def test_parse_errors(conn, form, msg):
    with pytest.raises(ValueError, match=msg):
        staff.parse_pool_accounts(form, conn, 1)
