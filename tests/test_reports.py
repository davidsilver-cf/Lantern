"""Donor giving reports: years, the giving summary grid, year-end statements and the pages."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import reports, staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


def test_fiscal_years_are_named_for_the_year_they_end():
    assert reports.year_of(date(2026, 6, 30), "fiscal", 6) == 2026
    assert reports.year_of(date(2026, 7, 1), "fiscal", 6) == 2027
    assert reports.year_of(date(2026, 7, 1), "calendar", 6) == 2026
    assert reports.year_of(date(2026, 12, 31), "fiscal", 12) == 2026
    assert reports.year_bounds(2027, "fiscal", 6) == (date(2026, 7, 1), date(2027, 6, 30))
    assert reports.year_bounds(2027, "fiscal", 2) == (date(2026, 3, 1), date(2027, 2, 28))
    assert reports.year_bounds(2026, "calendar", 6) == (date(2026, 1, 1), date(2026, 12, 31))
    assert reports.year_label(2027, "fiscal", 6) == "FY2027"
    assert reports.year_label(2027, "fiscal", 12) == "2027"
    assert reports.recent_years(date(2026, 12, 19), "fiscal", 6, 3) == [2025, 2026, 2027]


def test_grid_and_by_year():
    gifts = [
        {"id": 1, "gift_date": date(2025, 3, 1), "amount": Decimal("100"), "donor_id": 1, "donor": "Ada", "fund": "101 A"},
        {"id": 2, "gift_date": date(2026, 3, 1), "amount": Decimal("250"), "donor_id": 1, "donor": "Ada", "fund": "102 B"},
        {"id": 3, "gift_date": date(2026, 8, 1), "amount": Decimal("50"), "donor_id": 1, "donor": "Ada", "fund": "101 A"},
        {"id": 4, "gift_date": date(2026, 9, 1), "amount": Decimal("500"), "donor_id": 2, "donor": "Bo", "fund": "101 A"},
        {"id": 5, "gift_date": date(2020, 1, 1), "amount": Decimal("999"), "donor_id": 3, "donor": "Old", "fund": "101 A"},
    ]
    g = reports.grid(gifts, [2025, 2026], "calendar", 6, "donor_id", "donor")
    assert [r["name"] for r in g.rows] == ["Bo", "Ada"]           # largest total first; 2020 left out
    assert g.rows[1]["by_year"] == {2025: Decimal("100"), 2026: Decimal("300")}
    assert g.col_totals == {2025: Decimal("100"), 2026: Decimal("800")}
    assert (g.total, g.count) == (Decimal("900"), 4)

    fy = reports.grid(gifts, [2026, 2027], "fiscal", 6, "donor_id", "donor")
    assert fy.col_totals == {2026: Decimal("250"), 2027: Decimal("550")}

    years = reports.by_year(gifts[:3], "calendar", 12)
    assert [y["label"] for y in years] == ["2026", "2025"]
    assert years[0]["count"] == 2 and years[0]["total"] == Decimal("300") and years[0]["largest"] == Decimal("250")
    assert years[0]["funds"] == [("102 B", Decimal("250")), ("101 A", Decimal("50"))]


def test_pledge_position_never_negative():
    assert reports.pledge_position(Decimal("1000"), Decimal("400")) == Decimal("600")
    assert reports.pledge_position(Decimal("1000"), Decimal("1200")) == Decimal("0")


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS rep_test CASCADE")
        c.execute("CREATE SCHEMA rep_test")
        c.execute("SET search_path TO rep_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA rep_test CASCADE")


def add_gift(conn, donor, fund, when, amount, pledge=None):
    gid = conn.execute("""INSERT INTO gift (donor_id, fund_id, pledge_id, gift_date, amount, method)
                          VALUES (%s, %s, %s, %s, %s, 'check') RETURNING id""",
                       (donor, fund, pledge, when, amount)).fetchone()[0]
    conn.execute("UPDATE gift SET receipt_number = %s WHERE id = %s", (f"R-{when.year}-{gid:05d}", gid))


@needs_db
def test_statement_and_summary(conn):
    f1, f2 = [r["id"] for r in staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 2")]
    ada = conn.execute("INSERT INTO donor (name, address) VALUES ('Ada', '1 Main St') RETURNING id").fetchone()[0]
    bo = conn.execute("INSERT INTO donor (name) VALUES ('Bo') RETURNING id").fetchone()[0]
    pledge = conn.execute("""INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency,
                             first_due, present_value) VALUES (%s, %s, '2025-06-01', 3000, 3, 'annual', '2025-06-30', 3000)
                             RETURNING id""", (ada, f1)).fetchone()[0]
    add_gift(conn, ada, f1, date(2025, 6, 30), 1000, pledge)
    add_gift(conn, ada, f1, date(2026, 6, 30), 1000, pledge)
    add_gift(conn, ada, f2, date(2026, 11, 2), 250)
    add_gift(conn, bo, f2, date(2026, 7, 15), 5000)
    add_gift(conn, bo, f2, date(2027, 1, 3), 10)

    donor = staff.one(conn, "SELECT * FROM donor WHERE id = %s", (ada,))
    st = staff.statement_for(conn, donor, 2026)
    assert st["total"] == Decimal("1250") and len(st["gifts"]) == 2
    assert [p["balance"] for p in st["pledges"]] == [Decimal("1000")]
    st25 = staff.statement_for(conn, donor, 2025)
    assert st25["total"] == Decimal("1000") and st25["pledges"][0]["balance"] == Decimal("2000")
    assert staff.statement_years(conn, ada) == [2026, 2025]

    s = staff.giving_summary(conn, "calendar", 3, today=date(2026, 12, 19))
    assert s["years"] == [2024, 2025, 2026]
    assert s["donors"].col_totals[2026] == Decimal("6250")      # the 2027 gift is outside the range
    assert [r["name"] for r in s["donors"].rows] == ["Bo", "Ada"]

    conn.execute("UPDATE app_setting SET value = '6' WHERE key = 'fiscal_year_end_month'")
    fy = staff.giving_summary(conn, "fiscal", 3, today=date(2026, 12, 19))
    assert fy["years"] == [2025, 2026, 2027]
    assert fy["funds"].col_totals == {2025: Decimal("1000"), 2026: Decimal("1000"), 2027: Decimal("5260")}


@needs_db
def test_report_pages(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    f1 = staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 1")[0]["id"]
    ada = conn.execute("INSERT INTO donor (name) VALUES ('Ada <b>') RETURNING id").fetchone()[0]
    add_gift(conn, ada, f1, date(2026, 3, 1), 1200)
    add_gift(conn, ada, f1, date(2025, 3, 1), 800)

    recent_years = reports.recent_years  # the years below are fixed, so the test's today is too
    monkeypatch.setattr(reports, "recent_years", lambda today, *args: recent_years(date(2026, 12, 19), *args))
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Drep_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/reports", follow_redirects=False).status_code in (302, 303)
        client.post("/login", data={"token": "admin"})

        page = client.get(f"/donors/{ada}").text
        assert "Giving by year" in page and f"/donors/{ada}/statement?year=2025" in page
        assert "Ada &lt;b&gt;" in page

        r = client.post("/setup/letterhead", data={"org_name": "Northfield Foundation",
                                                     "org_address": "1 Elm St", "org_tax_id": "12-3456789"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/setup/accounts")
        setup = client.get("/setup/accounts?letterhead=1").text
        assert "Letterhead saved" in setup and "Northfield Foundation" in setup
        assert "Letterhead" not in client.get("/reports").text

        stmt = client.get(f"/donors/{ada}/statement?year=2026").text
        assert "2026 giving statement" in stmt and "$1,200.00" in stmt and "$800.00" not in stmt
        assert "Northfield Foundation" in stmt and "12-3456789" in stmt
        assert client.get(f"/donors/{ada}/statement").status_code == 200   # defaults to latest year

        batch = client.get("/reports/statements?year=2025").text
        assert "$800.00" in batch and "1 donor gave in 2025" in batch

        rep = client.get("/reports?basis=fiscal&years=3").text
        assert "Giving summary" in rep and "FY2026" in rep and "$2,000.00" in rep

        csv = client.get("/reports/giving.csv?basis=calendar&years=3&by=fund")
        assert csv.headers["content-type"].startswith("text/csv")
        lines = csv.text.strip().splitlines()
        assert lines[0].startswith("Fund,2024,2025,2026,Total,Gifts")
        assert lines[-1] == "Total,0.00,800.00,1200.00,2000.00,2"
