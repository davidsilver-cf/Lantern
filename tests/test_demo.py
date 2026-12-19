"""Demo data: Load fills Pool 1 from 1/1/2022 following VSMGX, Clear removes only demo rows."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import demo, staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()
TODAY = date(2026, 12, 19)


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS demo_test CASCADE")
        c.execute("CREATE SCHEMA demo_test")
        c.execute("SET search_path TO demo_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA demo_test CASCADE")


def test_months_run_from_january_2022_to_last_finished_month():
    span = demo.months(TODAY)
    assert span[0] == (2022, 1) and span[-1] == (2026, 11) and len(span) == 59
    assert demo.months(date(2026, 11, 30))[-1] == (2026, 10)


def test_2022_drawdown_matches_vsmgx():
    total = 1.0
    for r in demo.RETURNS[2022]:
        total *= 1 + r / 100
    assert round((total - 1) * 100, 1) == -16.0


def test_load_and_clear(conn):
    real_donor = conn.execute("INSERT INTO donor (name) VALUES ('Real Donor') RETURNING id").fetchone()[0]
    out = demo.load(conn, TODAY)
    assert out["months"] == 59 and len(out["funds"]) == 5
    pool = staff.rows(conn, "SELECT * FROM pool WHERE name = 'Pool 1'")[0]
    assert pool["manager_name"] == "Vanguard" and pool["fund_inception"] == date(1994, 9, 30)
    vals = staff.rows(conn, "SELECT * FROM pool_valuation WHERE pool_id = %s ORDER BY period_end", (pool["id"],))
    assert len(vals) == 59 and all(v["demo"] for v in vals)
    assert vals[0]["period_end"] == date(2022, 1, 31) and vals[-1]["period_end"] == date(2026, 11, 30)
    # Five funds hold positions, and 2022 ends below where it started.
    assert staff.rows(conn, "SELECT count(*) AS n FROM pool_allocation WHERE valuation_id = %s",
                      (vals[-1]["id"],))[0]["n"] == 5
    dec22 = next(v for v in vals if v["period_end"] == date(2022, 12, 31))
    assert dec22["unit_value"] < vals[0]["unit_value_begin"] * Decimal("0.9")
    assert sum(v["income"] for v in vals) > 0 and sum(v["management_fee"] for v in vals) > 0
    assert staff.rows(conn, "SELECT count(*) AS n FROM distribution WHERE demo AND status = 'approved'")[0]["n"] == 25
    assert demo.status(conn)["loaded"]
    with pytest.raises(demo.DemoError, match="already loaded"):
        demo.load(conn, TODAY)

    demo.clear(conn)
    assert not demo.status(conn)["loaded"]
    assert staff.rows(conn, "SELECT count(*) AS n FROM pool_valuation")[0]["n"] == 0
    assert staff.rows(conn, "SELECT id FROM donor") == [{"id": real_donor}]
    pool = staff.rows(conn, "SELECT * FROM pool WHERE name = 'Pool 1'")[0]
    assert pool["manager_name"] is None and pool["fund_inception"] is None


def test_load_refuses_a_pool_with_valuations(conn):
    demo.load(conn, TODAY)
    conn.execute("UPDATE pool_valuation SET demo = FALSE")
    conn.execute("UPDATE donor SET demo = FALSE; UPDATE gift SET demo = FALSE; UPDATE distribution SET demo = FALSE")
    with pytest.raises(demo.DemoError, match="already has valuations"):
        demo.load(conn, TODAY)


def test_clear_refuses_when_own_valuations_follow(conn):
    demo.load(conn, TODAY)
    conn.execute("UPDATE pool_valuation SET demo = FALSE WHERE period_end = '2026-11-30'")
    with pytest.raises(demo.DemoError, match="after the demo ones"):
        demo.clear(conn)
