"""Donors and Campfire customers: list, create, link, never for sample donors."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import psycopg
import pytest

from app import customers as cust
from app import staff
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


class FakeClient:
    def __init__(self, pages=(), status=200, created=None):
        self.pages, self.status, self.created, self.calls, self.posts = list(pages), status, created, [], []

    def get(self, path, params=None):
        self.calls.append((path, params))
        return httpx.Response(self.status, json=self.pages[len(self.calls) - 1])

    def post(self, path, json=None):
        self.posts.append((path, json))
        return httpx.Response(self.status, json=self.created or {})

    patch_status = 200

    def patch(self, path, json=None):
        self.posts.append(("PATCH " + path, json))
        return httpx.Response(self.patch_status, json={"id": 0, **(json or {})})


def test_fetch_customers_keeps_only_customers_and_follows_pages():
    client = FakeClient([
        {"results": [{"id": 7, "name": "Ada Lovelace ", "vendor_type": "customer", "email": "ada@example.com"},
                     {"id": 8, "name": "Vanguard", "vendor_type": "vendor"}],
         "next": "https://api.meetcampfire.com/coa/api/vendor?cursor=x&vendor_type=customer"},
        {"results": [{"id": 9, "name": "Reyes Foundation", "vendor_type": "customer"}], "next": None},
    ])
    got = cust.fetch_customers(client)
    assert [c["name"] for c in got] == ["Ada Lovelace", "Reyes Foundation"]
    assert client.calls[0][1]["vendor_type"] == "customer"
    assert client.calls[1] == ("/coa/api/vendor?cursor=x&vendor_type=customer", None)


def test_list_without_permission_says_which():
    with pytest.raises(cust.CustomerError, match="vendors:read"):
        cust.fetch_customers(FakeClient([{}], status=403))


def test_payload_carries_contact_and_address():
    body = cust.customer_payload({"id": 4, "name": " Reyes Foundation ", "kind": "organization",
                                  "email": "give@reyes.org", "phone": "555-0100",
                                  "address": "12 Elm St\nSpringfield, IL 62701\n"})
    assert body == {"vendor_type": "customer", "name": "Reyes Foundation", "status": "ACTIVE",
                    "external_id": "lantern-donor-4", "company_name": "Reyes Foundation",
                    "email": "give@reyes.org", "phone_number": "555-0100",
                    "billing_addressee": "Reyes Foundation", "billing_address_street_1": "12 Elm St",
                    "billing_city": "Springfield", "billing_state": "IL", "billing_zip_code": "62701"}
    two = cust.customer_payload({"id": 5, "name": "Ann", "address": "1 Main St\nSuite 4\nAny town NY 10022-1234"})
    assert (two["billing_address_street_1"], two["billing_address_street_2"], two["billing_city"],
            two["billing_state"], two["billing_zip_code"]) == ("1 Main St", "Suite 4", "Any town", "NY", "10022-1234")
    abroad = cust.customer_payload({"id": 6, "name": "Bo", "address": "5 Rue X\n75001 Paris"})
    assert abroad["billing_address_street_2"] == "75001 Paris" and "billing_city" not in abroad


def test_create_refuses_sample_donors_and_reports_permission():
    with pytest.raises(cust.CustomerError, match="Sample donors"):
        cust.create_customer(FakeClient(), {"id": 1, "name": "X", "demo": True})
    with pytest.raises(cust.CustomerError, match="vendors:write"):
        cust.create_customer(FakeClient(status=403), {"id": 1, "name": "X"})
    c = cust.create_customer(FakeClient(status=201, created={"id": 55, "name": "X"}), {"id": 1, "name": "X"})
    assert c["id"] == 55


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS cust_test CASCADE")
        c.execute("CREATE SCHEMA cust_test")
        c.execute("SET search_path TO cust_test")
        c.execute(SCHEMA)
        seed(c)
        c.execute("INSERT INTO campfire_connection (tenant_id, tenant_name, access_token_enc, refresh_token_enc, "
                  "scopes, access_expires_at, refresh_expires_at) VALUES (46933, 'DS - Lantern', '', '', '', now(), now())")
        yield c
        c.execute("DROP SCHEMA cust_test CASCADE")


@needs_db
def test_create_link_and_refuse_double_link(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    from app.main import app

    fake = FakeClient(status=201, created={"id": 901, "name": "Ada", "email": "ada@example.com"})
    monkeypatch.setattr(main, "campfire_client", lambda tenant_id: fake)
    cust.save_customers(conn, 46933, [{"id": 700, "name": "Old Customer", "email": None, "status": "ACTIVE"}])
    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dcust_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com"}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data={"token": "admin"})
        form = client.get("/donors/new").text
        assert "Create a new customer in Campfire" in form and "Old Customer" in form

        r = client.post("/donors/new", follow_redirects=False,
                        data={"name": "Ada", "kind": "individual", "email": "ada@example.com", "customer": "new"})
        assert r.status_code == 303 and "cf_error" not in r.headers["location"]
        ada = staff.one(conn, "SELECT * FROM donor WHERE name = 'Ada'")
        assert ada["campfire_customer_id"] == 901
        assert fake.posts[0][1]["vendor_type"] == "customer" and fake.posts[0][1]["email"] == "ada@example.com"

        # Editing a linked donor updates their Campfire customer; a refusal is shown, the edit is kept.
        r = client.post(f"/donors/{ada['id']}/edit", follow_redirects=False,
                        data={"name": "Ada Lovelace", "kind": "individual", "address": "1 Main St\nAny town, NY 10022"})
        assert r.status_code == 303 and "cf_error" not in r.headers["location"]
        path, body = fake.posts[-1]
        assert path == "PATCH /coa/api/vendor/901" and body["name"] == "Ada Lovelace" and body["email"] is None
        assert (body["billing_city"], body["billing_state"], body["billing_zip_code"]) == ("Any town", "NY", "10022")
        assert "external_id" not in body and "vendor_type" not in body
        fake.patch_status = 400
        r = client.post(f"/donors/{ada['id']}/edit", follow_redirects=False, data={"name": "Ada L", "kind": "individual"})
        assert "cf_error" in r.headers["location"] and "wasn" in client.get(r.headers["location"]).text
        assert staff.one(conn, "SELECT name FROM donor WHERE id = %s", (ada["id"],))["name"] == "Ada L"
        fake.posts = fake.posts[:1]

        r = client.post("/donors/new", follow_redirects=False, data={"name": "Bo", "kind": "individual", "customer": "700"})
        bo = staff.one(conn, "SELECT * FROM donor WHERE name = 'Bo'")
        assert bo["campfire_customer_id"] == 700
        again = client.post("/donors/new", data={"name": "Cy", "kind": "individual", "customer": "700"})
        assert again.status_code == 400 and "already linked to Bo" in again.text

        client.post(f"/donors/{bo['id']}/customer", data={"action": "unlink"})
        assert staff.one(conn, "SELECT campfire_customer_id FROM donor WHERE id = %s", (bo["id"],))["campfire_customer_id"] is None
        page = client.get(f"/donors/{bo['id']}").text
        assert "Create in Campfire" in page and "Old Customer" in page

        conn.execute("UPDATE donor SET demo = TRUE WHERE id = %s", (bo["id"],))
        r = client.post(f"/donors/{bo['id']}/customer", data={"action": "create"}, follow_redirects=False)
        assert "Sample" in r.headers["location"] or "sample" in r.headers["location"].lower()
        assert len(fake.posts) == 1
