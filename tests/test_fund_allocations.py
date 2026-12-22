"""Allocation records: saved fund splits used by gifts and distributions (Dave, 2026-12-21)."""

from __future__ import annotations

import os
from decimal import Decimal as D
from pathlib import Path

import psycopg
import pytest

from app import allocations, fund_allocations, staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


def test_parse_lines_rules():
    assert fund_allocations.parse_lines([("1", "60"), ("2", "40%"), ("", "")]) == [(1, D("60")), (2, D("40"))]
    for pairs, why in [([("1", "60"), ("2", "30")], "add up to 90%"), ([("1", "50"), ("1", "50")], "only once"),
                       ([("x", "100")], "Pick a fund"), ([("1", "0"), ("2", "100")], "above 0"), ([], "at least one")]:
        with pytest.raises(ValueError, match=why):
            fund_allocations.parse_lines(pairs)


def test_split_puts_rounding_on_largest_line():
    parts = fund_allocations.split(D("100"), [(1, D("33.3333")), (2, D("33.3333")), (3, D("33.3334"))])
    assert parts == [(1, D("33.33")), (2, D("33.33")), (3, D("33.34"))] and sum(a for _, a in parts) == D("100")


@pytest.fixture
def app_client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS fa_test CASCADE")
        c.execute("CREATE SCHEMA fa_test")
        c.execute("SET search_path TO fa_test")
        c.execute(SCHEMA)
        seed(c)
        allocations.ensure_defaults(c)
        monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dfa_test")
        for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
            monkeypatch.setenv(k, v)
        with TestClient(app, base_url="https://testserver") as client:
            client.post("/login", data={"token": "admin"})
            yield c, client
        c.execute("DROP SCHEMA fa_test CASCADE")


def test_donor_default_allocation_fills_gifts_and_splits_distributions(app_client):
    conn, client = app_client
    funds = {f["number"]: f["id"] for f in staff.rows(conn, "SELECT id, number FROM fund")}
    donor = conn.execute("INSERT INTO donor (name) VALUES ('Ellison') RETURNING id").fetchone()[0]

    bad = client.post("/allocations/new", data={"name": "Bad", "donor_id": str(donor),
                                                 "fund_id": [str(funds["101"]), str(funds["102"])], "pct": ["60", "30"]})
    assert bad.status_code == 400 and "add up to 90%" in bad.text
    r = client.post("/allocations/new", follow_redirects=False,
                    data={"name": "Ellison standard", "donor_id": str(donor), "make_default": "1",
                          "fund_id": [str(funds["101"]), str(funds["102"])], "pct": ["60", "40"]})
    assert r.status_code == 303 and r.headers["location"] == f"/donors/{donor}"
    alloc = staff.rows(conn, "SELECT id FROM fund_allocation")[0]["id"]
    assert staff.rows(conn, "SELECT default_allocation_id FROM donor WHERE id = %s", (donor,))[0]["default_allocation_id"] == alloc
    page = client.get(f"/donors/{donor}").text
    assert "Ellison standard" in page and "Default" in page and "60%" in page
    assert "Ellison standard" in client.get("/gifts/new").text  # offered in the gift form's picker

    # The gift form posts the lines the record filled in, plus which record it was.
    r = client.post("/gifts/new", follow_redirects=False,
                    data={"donor_id": str(donor), "gift_date": "2026-12-01", "method": "check", "allocation_id": str(alloc),
                          "total": "1000", "fund_id": [str(funds["101"]), str(funds["102"])], "amount": ["600", "400"]})
    assert r.status_code == 303
    assert {g["allocation_id"] for g in staff.rows(conn, "SELECT allocation_id FROM gift")} == {alloc}

    r = client.post("/distributions/new", follow_redirects=False,
                    data={"allocation_id": str(alloc), "amount": "1,000.01", "purpose": "Scholarships",
                          "requested_by": "Pat", "action": "draft"})
    assert r.status_code == 303
    dists = staff.rows(conn, "SELECT * FROM distribution ORDER BY id")
    assert [(d["fund_id"], d["amount"]) for d in dists] == [(funds["101"], D("600.01")), (funds["102"], D("400.00"))]
    assert dists[0]["request_id"] == dists[1]["request_id"] == dists[0]["id"]
    assert "Split by Ellison standard" in client.get("/distributions").text
    client.post(f"/distributions/{dists[1]['id']}/submit")
    assert {d["status"] for d in staff.rows(conn, "SELECT status FROM distribution")} == {"submitted"}

    # Deleting the record keeps the gifts and distributions it filled.
    client.post(f"/allocations/{alloc}/delete")
    assert staff.rows(conn, "SELECT count(*) AS n FROM gift")[0]["n"] == 2
    assert staff.rows(conn, "SELECT default_allocation_id FROM donor")[0]["default_allocation_id"] is None


def test_donor_edit_changes_details_only(app_client):
    conn, client = app_client
    donor = conn.execute("INSERT INTO donor (name, campfire_customer_id) VALUES ('Old name', 77) RETURNING id").fetchone()[0]
    page = client.get(f"/donors/{donor}").text
    assert f"/donors/{donor}/edit" in page
    form = client.get(f"/donors/{donor}/edit").text
    assert "Edit donor" in form and "Old name" in form and "Save changes" in form
    bad = client.post(f"/donors/{donor}/edit", data={"name": " ", "kind": "individual"})
    assert bad.status_code == 400
    r = client.post(f"/donors/{donor}/edit", follow_redirects=False,
                    data={"name": "New name", "kind": "individual", "email": "a@example.org", "address": "1 Main St"})
    assert r.status_code == 303
    d = staff.rows(conn, "SELECT * FROM donor WHERE id = %s", (donor,))[0]
    assert (d["name"], d["email"], d["address"], d["campfire_customer_id"]) == ("New name", "a@example.org", "1 Main St", 77)
