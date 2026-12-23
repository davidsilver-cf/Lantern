"""Summary tiles open the list behind their number (Dave, 2026-12-23)."""

from __future__ import annotations

import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import allocations, overview, staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


@pytest.fixture
def app_client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS drill_test CASCADE")
        c.execute("CREATE SCHEMA drill_test")
        c.execute("SET search_path TO drill_test")
        c.execute(SCHEMA)
        seed(c)
        allocations.ensure_defaults(c)
        monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Ddrill_test")
        for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
            monkeypatch.setenv(k, v)
        with TestClient(app, base_url="https://testserver") as client:
            client.post("/login", data={"token": "admin"})
            yield c, client
        c.execute("DROP SCHEMA drill_test CASCADE")


def tile(page: str, label: str) -> tuple[str, str]:
    """(link, value) of the tile with this label."""
    m = re.search(rf'<a class="drill" href="([^"]+)">{re.escape(label)}</a></div>\s*<div class="value[^"]*">([^<]*)<', page)
    assert m, f"no linked tile {label}"
    return m[1].replace("&amp;", "&"), m[2]


def total_row(page: str) -> str:
    return re.search(r'<tr class="total">.*?</tr>', page, re.S)[0]


@needs_db
def test_dashboard_tiles_open_lists_that_add_up(app_client):
    conn, client = app_client
    fund = staff.one(conn, "SELECT id FROM fund WHERE number = '101'")["id"]
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    year = date.today().year

    def pledge(total, status="active"):
        return conn.execute("""
            INSERT INTO pledge (donor_id, fund_id, pledge_date, total_amount, installments, frequency, first_due,
                                discount_rate, present_value, status)
            VALUES (%s, %s, %s, %s, 1, 'annual', %s, 0, %s, %s) RETURNING id
        """, (donor, fund, date(year, 1, 1), total, date(year, 1, 1), total, status)).fetchone()[0]

    part_paid, paid_up = pledge(5000), pledge(700)
    pledge(9000, "cancelled")

    def gift(n, day, amount, pledge_id=None, je=None):
        conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method, receipt_number, pledge_id, campfire_je_id) "
                     "VALUES (%s, %s, %s, %s, 'check', %s, %s, %s)", (donor, fund, day, amount, f"R{n}", pledge_id, je))

    gift(1, date(year, 1, 1), 1000, part_paid)
    gift(2, date(year, 1, 2), 700, paid_up)
    gift(3, date(year - 1, 12, 31), 250, je=77)
    for status, amount in (("draft", 10), ("submitted", 20), ("submitted", 30)):
        conn.execute("INSERT INTO distribution (fund_id, amount, purpose, requested_by, status) VALUES (%s, %s, 'x', 'y', %s)",
                     (fund, amount, status))

    home = client.get("/").text
    assert tile(home, "Gifts this year") == (f"/gifts?from={year}-01-01", "$1,700.00")
    assert 'data-url-dates' in client.get(f"/gifts?from={year}-01-01").text

    href, value = tile(home, "Open pledges")
    page = client.get(href).text
    assert value == "$4,000.00" and value in total_row(page) and "Total (1)" in page
    assert "Total (3)" in client.get("/pledges").text

    href, value = tile(home, "Distributions waiting")
    page = client.get(href).text
    assert value == "2" and "Total (2)" in page and "$50.00" in total_row(page)
    assert "Total (3)" in client.get("/distributions?status=nonsense").text
    assert "No distributions with the status" in client.get("/distributions?status=rejected").text

    assert '<a href="/gifts?posted=no">2 gifts not posted yet</a>' in home
    page = client.get("/gifts?posted=no").text
    assert "$1,700.00" in total_row(page) and "R3" not in page

    href, _ = tile(client.get("/reports?years=3").text, "Total given")
    assert href == f"/gifts?from={year - 2}-01-01&to={year}-12-31"


@needs_db
def test_page_tiles_point_at_sections_that_exist(app_client):
    conn, client = app_client
    client.post("/demo/load")
    pool = staff.one(conn, "SELECT pool_id AS id FROM pool_valuation LIMIT 1")["id"]
    fund = staff.one(conn, "SELECT fund_id AS id FROM pool_allocation LIMIT 1")["id"]
    for url in ("/", f"/pools/{pool}", f"/funds/{fund}", "/reports"):
        page = client.get(url).text
        links = [h.replace("&amp;", "&") for h in re.findall(r'<a class="drill" href="([^"]+)"', page)]
        assert len(links) >= 4
        for href in links:
            path, _, anchor = href.partition("#")
            target = client.get(path) if path else None
            assert target is None or target.status_code == 200, href
            assert not anchor or f'id="{anchor}"' in (target.text if target else page), href

    # Last period return and Growth over contributions: the rollforward has the same gain, split by pool.
    home = client.get("/").text
    shown = re.search(r'Last period return</a>.*?<div class="note">([+−]\$[\d,.]+)', home, re.S)[1]
    href, _ = tile(home, "Last period return")
    start, end = re.search(r"rf_start=([\d-]+)&rf_end=([\d-]+)", href).groups()
    lines = staff.rollforward_lines(conn, "all", None, date.fromisoformat(start), date.fromisoformat(end))
    assert staff.TEMPLATES.env.filters["signed"](sum((ln.investment_return for ln in lines), Decimal(0))) == shown
    _, growth = tile(home, "Growth over contributions")
    lines = staff.rollforward_lines(conn, "all", None, date(1900, 1, 1), date.today())
    assert staff.TEMPLATES.env.filters["signed"](sum((ln.investment_return for ln in lines), Decimal(0))) == growth


def test_bucket_start():
    assert overview.bucket_start({"period_end": date(2026, 11, 30), "frequency": "quarterly"}) == date(2026, 10, 1)
    assert overview.bucket_start({"period_end": date(2026, 11, 30), "frequency": "monthly"}) == date(2026, 11, 1)
