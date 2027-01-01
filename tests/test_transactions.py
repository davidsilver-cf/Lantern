"""Transactions subtabs: donations, contributions and allocations for a fund and a pool."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import staff
from app.seed import seed

from .invested import invest_gifts

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS tx_test CASCADE")
        c.execute("CREATE SCHEMA tx_test")
        c.execute("SET search_path TO tx_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA tx_test CASCADE")


def save_valuation(conn, pool, end, mv, income=Decimal(0)):
    result, _ = staff.compute_valuation(conn, pool, end, mv, Decimal("10"), Decimal(0), Decimal(0), income)
    vid = conn.execute("""
        INSERT INTO pool_valuation (pool_id, period_end, frequency, market_value, opening_value, contributions,
            distributions, net_flows, income, realized_gl, unrealized_gl, management_fee, other_fees, gain,
            units_begin, units_new, total_units, unit_value_begin, unit_value)
        VALUES (%s, %s, 'quarterly', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (pool["id"], end, mv, result.opening_value, result.contributions, result.distributions, result.net_flows,
          result.income, result.realized, result.unrealized, result.management_fee, result.other_fees, result.gain,
          result.units_begin, result.units_new, result.total_units, result.unit_value_open,
          result.unit_value_close)).fetchone()[0]
    for a in result.allocations:
        conn.execute("""
            INSERT INTO pool_allocation (valuation_id, fund_id, opening_balance, contributions, distributions, income,
                realized_gl, unrealized_gl, management_fee, other_fees, units_begin, units_new, units, ownership,
                gain, closing_balance)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (vid, a.fund_id, a.opening_balance, a.contributions, a.distributions, a.income, a.realized,
              a.unrealized, a.management_fee, a.other_fees, a.units_begin, a.units_new, a.units, a.ownership,
              a.gain, a.closing_balance))


def test_fund_and_pool_transactions(conn):
    pool = staff.one(conn, "SELECT * FROM pool WHERE name = 'Pool 1'")
    fund_a, fund_b = [r["id"] for r in staff.rows(conn, "SELECT id FROM fund WHERE pool_id = %s ORDER BY number LIMIT 2",
                                                   (pool["id"],))]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    for fund, day, amount in [(fund_a, date(2026, 2, 1), 1000), (fund_b, date(2026, 5, 1), 3000)]:
        conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, receipt_number) "
                     "VALUES (%s, %s, %s, %s, 'check', %s)", (donor, fund, day, amount, f"R-{fund}"))
    invest_gifts(conn)
    save_valuation(conn, pool, date(2026, 3, 31), Decimal("1050"))
    save_valuation(conn, pool, date(2026, 6, 30), Decimal("4200"), income=Decimal("40"))

    fund_tx = staff.transactions(conn, fund_ids=[fund_a])
    assert [g["amount"] for g in fund_tx["donations"]] == [Decimal("1000.00")]
    assert len(fund_tx["contributions"]) == 1 and len(fund_tx["allocations"]) == 2
    assert [t["kind"] for t in fund_tx["all"]] == ["Allocation", "Allocation", "Contribution", "Donation"]

    pool_tx = staff.transactions(conn, fund_ids=[fund_a, fund_b], pool_id=pool["id"])
    assert len(pool_tx["donations"]) == 2
    assert sum(a["contributions"] for a in pool_tx["contributions"]) == Decimal("4000.00")
    # Every period's result is fully allocated: fund gains add up to the pool's gain.
    pool_gain = sum(v["gain"] for v in staff.rows(conn, "SELECT gain FROM pool_valuation"))
    assert sum(a["gain"] for a in pool_tx["allocations"]) == pool_gain
    newest = pool_tx["all"][0]
    assert newest["date"] == date(2026, 6, 30) and newest["valuation"][0] == pool["id"]
