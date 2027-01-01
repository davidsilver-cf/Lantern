"""Rollforward report: beginning to ending value for a pool, a fund by pool, and a donor by fund."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app import allocations, rollforward as rf, staff
from app.seed import seed

from .invested import invest_gifts

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()
D = Decimal


def P(end, opening, contrib, closing, dist="0", inc="0", real="0", unreal=None, fees="0", ub=None, u=None):
    opening, contrib, closing, dist, inc, real, fees = map(D, (opening, contrib, closing, dist, inc, real, fees))
    if unreal is None:
        unreal = closing - opening - contrib + dist - inc - real + fees
    return rf.Period(end, opening, contrib, dist, inc, real, D(unreal), fees, closing,
                     None if ub is None else D(ub), None if u is None else D(u))


PERIODS = [
    P(date(2026, 3, 31), "0", "1000", "1050", inc="10", fees="2", ub="0", u="100"),
    P(date(2026, 6, 30), "1050", "500", "1600", dist="100", inc="12", real="5", fees="3", ub="100", u="140"),
    P(date(2026, 9, 30), "1600", "0", "1550", inc="8", real="-20", fees="3", ub="140", u="140"),
]


def test_roll_reads_the_range_off_the_valuations():
    line = rf.roll(PERIODS, date(2026, 4, 1), date(2026, 9, 30), "Pool 1", unitized=True)
    assert line.begin_asof == date(2026, 3, 31) and line.end_asof == date(2026, 9, 30) and line.valuations == 2
    assert (line.begin_corpus, line.begin_value, line.begin_shares) == (D("1000"), D("1050"), D("100"))
    assert (line.contributions, line.distributions, line.income, line.realized, line.fees) == \
        (D("500"), D("100"), D("20"), D("-15"), D("6"))
    assert (line.end_corpus, line.end_value, line.end_shares) == (D("1500"), D("1550"), D("140"))
    assert line.difference == 0


def test_roll_with_nothing_in_range_carries_the_beginning():
    line = rf.roll(PERIODS, date(2026, 10, 1), date(2026, 12, 31), "Pool 1", unitized=True)
    assert line.valuations == 0 and line.begin_value == line.end_value == D("1550")
    assert line.end_shares == D("140") and line.contributions == 0 and line.difference == 0
    first = rf.roll(PERIODS, date(2020, 1, 1), date(2026, 3, 31), "Pool 1", unitized=True)
    assert first.begin_value == 0 and first.begin_shares == 0 and first.begin_asof is None
    assert first.end_value == D("1050") and first.end_corpus == D("1000")


def test_add_up_and_shares_only_for_one_unitized_pool():
    a = rf.roll(PERIODS, date(2026, 1, 1), date(2026, 12, 31), "Pool 1", unitized=True)
    b = rf.roll(PERIODS, date(2026, 1, 1), date(2026, 12, 31), "Pool 3")
    total = rf.add_up("Total", [a, b])
    assert total.end_value == D("3100") and total.difference == 0 and not total.unitized
    assert rf.add_up("101", [a]).end_shares == D("140")


def test_ranges():
    today = date(2026, 12, 19)
    names = [p["label"] for p in rf.presets(today, 6)]
    assert names == ["FY2027 to date", "FY2026", "2026 to date", "2025", "Since inception"]
    assert rf.parse_range(None, None, today, 6) == (date(2026, 7, 1), today, None)
    assert rf.parse_range("2026-01-01", "2026-03-31", today, 6) == (date(2026, 1, 1), date(2026, 3, 31), None)
    assert rf.parse_range("2026-05-01", "2026-03-31", today, 6)[2] == "The end date is before the start date"
    assert rf.parse_range("junk", "", today, 6)[2] == "Enter dates as YYYY-MM-DD"


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS rf_test CASCADE")
        c.execute("CREATE SCHEMA rf_test")
        c.execute("SET search_path TO rf_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA rf_test CASCADE")


@needs_db
def test_pool_fund_and_donor_reports_tie(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    pools = {p["name"]: p for p in staff.rows(conn, "SELECT * FROM pool")}
    p1, p3 = pools["Pool 1"], pools["Pool 3"]
    assert p1["unitized"] and not p3["unitized"]
    f1, f2 = [r["id"] for r in staff.rows(conn, "SELECT id FROM fund ORDER BY number LIMIT 2")]
    allocations.set_fund_mix(conn, f1, {p1["id"]: D("60"), p3["id"]: D("40")})
    allocations.set_fund_mix(conn, f2, {p1["id"]: D("100")})
    ada = conn.execute("INSERT INTO donor (name) VALUES ('Ada') RETURNING id").fetchone()[0]
    bo = conn.execute("INSERT INTO donor (name) VALUES ('Bo') RETURNING id").fetchone()[0]

    def gift(donor, fund, when, amount):
        gid = conn.execute("INSERT INTO gift (donor_id, fund_id, gift_date, amount, method) "
                           "VALUES (%s, %s, %s, %s, 'check') RETURNING id", (donor, fund, when, amount)).fetchone()[0]
        allocations.set_gift_slices(conn, gid, D(amount), allocations.all_mixes(conn)[fund], custom=False)
        invest_gifts(conn)

    def distribution(fund, when, amount):
        did = conn.execute("INSERT INTO distribution (fund_id, amount, purpose, requested_by, status, created_at) "
                           "VALUES (%s, %s, 'Scholarships', 'Dana', 'approved', %s) RETURNING id",
                           (fund, amount, when)).fetchone()[0]
        allocations.set_distribution_slices(conn, did, D(amount), allocations.all_mixes(conn)[fund])

    gift(ada, f1, date(2026, 1, 10), "10000")
    gift(bo, f1, date(2026, 2, 5), "5000")
    gift(bo, f2, date(2026, 2, 20), "8000")
    gift(ada, f1, date(2026, 4, 15), "3000")
    distribution(f1, date(2026, 5, 20), "600")
    gift(bo, f2, date(2026, 7, 9), "2000")

    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Drf_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        assert "No pool has been valued yet" in client.get("/").text
        for pool, end, mv, inc, real, fee in [
            (p1, "2026-03-31", "17400", "40", "15", "9"),
            (p3, "2026-03-31", "6100", "20", "0", "3"),
            (p1, "2026-06-30", "19500", "55", "-30", "11"),
            (p3, "2026-06-30", "7350", "25", "10", "4"),
            (p1, "2026-09-30", "21900", "60", "25", "12"),
            (p3, "2026-09-30", "7400", "22", "-5", "4"),
        ]:
            r = client.post(f"/pools/{pool['id']}/valuations", follow_redirects=False,
                            data={"period_end": end, "frequency": "quarterly", "market_value": mv, "income": inc,
                                  "realized_gl": real, "management_fee": fee, "other_fees": "1", "action": "save"})
            assert r.status_code == 303, r.text[:400]

        ranges = [(date(2026, 1, 1), date(2026, 12, 31)), (date(2026, 4, 1), date(2026, 9, 30)),
                  (date(2026, 5, 1), date(2026, 6, 30)), (date(2026, 7, 1), date(2026, 8, 31))]
        for start, end in ranges:
            for pool in (p1, p3):
                pl = rf.for_pool(conn, pool, start, end)[0]
                assert pl.difference == 0 and pl.end_corpus == pl.begin_corpus + pl.contributions
                by_fund = [ln for f in (f1, f2) for ln in rf.for_fund(conn, f, start, end) if ln.label == pool["name"]]
                for a in rf.AMOUNTS:   # funds add up to the pool
                    assert sum((getattr(ln, a) for ln in by_fund), D(0)) == getattr(pl, a), (start, pool["name"], a)
            for f in (f1, f2):
                fund_total = rf.add_up("Total", rf.for_fund(conn, f, start, end))
                assert fund_total.difference == 0
                donors = [ln for d in (ada, bo) for ln in rf.for_donor(conn, d, start, end) if ln.href == f"/funds/{f}"]
                for ln in donors:
                    assert ln.difference == 0
                for a in rf.AMOUNTS:   # donors add up to the fund
                    assert sum((getattr(ln, a) for ln in donors), D(0)) == getattr(fund_total, a), (start, f, a)

        # Fund 1: one line per pool, with shares only in the unitized one.
        lines = rf.for_fund(conn, f1, date(2026, 4, 1), date(2026, 6, 30))
        assert [ln.label for ln in lines] == ["Pool 1", "Pool 3"]
        assert lines[0].unitized and lines[0].begin_shares > 0 and lines[1].end_shares is None
        assert lines[0].distributions == D("360.00") and lines[1].distributions == D("240.00")
        assert lines[0].contributions == D("1800.00") and lines[0].begin_corpus == D("9000.00")
        ada_lines = rf.for_donor(conn, ada, date(2026, 4, 1), date(2026, 6, 30))
        assert [ln.label.split()[0] for ln in ada_lines] == ["101"] and ada_lines[0].contributions == D("3000")
        # Bo gave to fund 2 in July, after this range: still a line, since he held fund 2 already.
        assert len(rf.for_donor(conn, bo, date(2026, 4, 1), date(2026, 6, 30))) == 2

        for path in (f"/pools/{p1['id']}", f"/funds/{f1}", f"/donors/{ada}"):
            page = client.get(f"{path}?rf_start=2026-04-01&rf_end=2026-06-30")
            assert page.status_code == 200 and "Rollforward" in page.text and "Beginning corpus" in page.text
            assert 'value="2026-04-01"' in page.text and "Dividends &amp; interest" in page.text
            csv = client.get(f"{path}/rollforward.csv?start=2026-04-01&end=2026-06-30")
            assert csv.status_code == 200 and "Beginning corpus" in csv.text
        assert "Ending shares" in client.get(f"/pools/{p1['id']}").text
        assert "Ending shares" not in client.get(f"/pools/{p3['id']}").text
        assert "end date is before" in client.get(f"/funds/{f1}?rf_start=2026-06-01&rf_end=2026-01-01").text
        assert client.get(f"/funds/{f1}/rollforward.csv?start=2026-06-01&end=2026-01-01").status_code == 400
        fund_csv = client.get(f"/funds/{f1}/rollforward.csv?start=2026-01-01&end=2026-12-31").text.splitlines()
        assert fund_csv[0].startswith("Pool,") and fund_csv[-1].startswith("Total,") and len(fund_csv) == 4

        # The Dashboard shows every pool together, one rollforward line per pool plus the total.
        page = client.get("/?rf_start=2026-04-01&rf_end=2026-09-30").text
        assert "$29,300.00" in page
        order = [page.index(t) for t in ("Ending valuation", "Gifts this year", "Recent gifts", "Gifts by fund",
                                         "Value over time", "Return by period", "<h2>Rollforward")]
        assert order == sorted(order)
        assert "Enter a valuation" not in page and "NAV per share" not in page and "Ending shares" not in page and "Valuation history" not in page
        assert '"/rollforward.csv?start=2026-04-01&amp;end=2026-09-30"' in page
        all_csv = client.get("/rollforward.csv?start=2026-01-01&end=2026-12-31").text.splitlines()
        assert [ln.split(",")[0] for ln in all_csv] == ["Pool", "Pool 1", "Pool 3", "Total"]
        held = staff.all_pools(conn)
        assert sum(h["closing_balance"] for h in held["charts"]["mix_rows"]) == held["latest"]["market_value"]
