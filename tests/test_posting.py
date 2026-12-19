"""Tags on each posted line: fund, pool, and the Restriction tag from the fund's restriction."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from app.posting import line_tags
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS post_test CASCADE")
        c.execute("CREATE SCHEMA post_test")
        c.execute("SET search_path TO post_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA post_test CASCADE")


def fund_id(conn, number):
    return conn.execute("SELECT id FROM fund WHERE number = %s", (number,)).fetchone()[0]


@pytest.mark.parametrize("number,restriction_tag", [
    ("101", 1492603),  # permanent -> With Donor Restrictions - Perpetual
    ("104", 1492602),  # temporary -> With Donor Restrictions - Temporary
    ("106", 1492601),  # board -> Without Donor Restrictions
])
def test_restriction_tag_follows_fund(conn, number, restriction_tag):
    tags = line_tags(conn, fund_id(conn, number))
    assert len(tags) == 3 and tags[-1] == restriction_tag


def test_changing_restriction_changes_tag(conn):
    fid = fund_id(conn, "104")
    conn.execute("UPDATE fund SET restriction = 'permanent' WHERE id = %s", (fid,))
    assert line_tags(conn, fid)[-1] == 1492603


def test_pass_through_has_no_restriction_tag(conn):
    tags = line_tags(conn, fund_id(conn, "112"))
    assert 1492601 not in tags and 1492602 not in tags and 1492603 not in tags
    assert len(tags) == 2
