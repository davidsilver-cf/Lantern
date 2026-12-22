"""Pledge installments read back from Campfire's contract-linked invoices (read only)."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest

from app import pledge_invoices as pi
from app.seed import seed

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()

INVOICES = {"results": [
    {"id": 501, "invoice_number": "INV-1", "client": 25372277, "revenue_contract": 900,
     "revenue_contract_number": "RC-1", "revenue_contract_name": "Silver pledge", "invoice_date": "2026-12-22",
     "due_date": "2026-12-22", "total_amount": "100.00", "amount_paid": "100.00", "amount_due": "0.00",
     "status": "paid", "paid_date": "2026-12-23"},
    {"id": 502, "invoice_number": "INV-2", "client": 25372277, "revenue_contract": 900,
     "invoice_date": "2027-01-22", "due_date": "2027-01-22", "total_amount": "100.00", "amount_paid": "0",
     "amount_due": "100.00", "status": "scheduled", "paid_date": None},
    {"id": 503, "invoice_number": "INV-3", "client": 25372277, "revenue_contract": 900,
     "invoice_date": "2027-02-22", "total_amount": "100.00", "status": "voided"},
], "next": None}
PAYMENTS = {"results": [
    {"id": 71, "invoice_id": 501, "amount": "100.00", "payment_date": "2026-12-23",
     "payment_type": "BANK_TRANSACTION", "voided_date": None},
    {"id": 72, "invoice_id": 501, "amount": "40.00", "payment_date": "2026-12-23",
     "payment_type": "MANUAL_TRANSACTION", "voided_date": "2026-12-24"},
], "next": None}


class FakeClient:
    def __init__(self, status=200):
        self.status, self.calls = status, []

    def get(self, path, params=None):
        self.calls.append((path, params))
        if self.status != 200:
            return httpx.Response(self.status, json={})
        return httpx.Response(200, json=INVOICES if path == pi.INVOICE_PATH else PAYMENTS)

    def post(self, *a, **k):  # pragma: no cover - must never be called
        raise AssertionError("read-back must not write to Campfire")

    patch = post


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS pinv_test CASCADE")
        c.execute("CREATE SCHEMA pinv_test")
        c.execute("SET search_path TO pinv_test")
        c.execute(SCHEMA)
        seed(c)
        yield c
        c.execute("DROP SCHEMA pinv_test CASCADE")


@needs_db
def test_refresh_reads_contract_invoices_and_payments(conn):
    client = FakeClient()
    assert pi.refresh(conn, client, 46933, 25372277) == 3
    path, params = client.calls[0]
    assert path == pi.INVOICE_PATH
    assert params["client"] == 25372277 and params["contract_linked"] == "true"
    # payments are read only for the invoice that shows money received
    assert [c[1]["invoice_id"] for c in client.calls[1:]] == [501]

    contracts = pi.contracts_for(conn, 25372277)
    assert [(c["id"], c["label"], c["invoices"]) for c in contracts] == [(900, "RC-1 · Silver pledge", 3)]

    billed = pi.for_contract(conn, 900)
    assert [i["invoice_number"] for i in billed["invoices"]] == ["INV-1", "INV-2"]  # voided left out
    assert billed["billed"] == Decimal("200.00")
    assert billed["collected"] == Decimal("100.00")  # voided payment left out

    # a second read updates in place
    assert pi.refresh(conn, client, 46933, 25372277) == 3
    assert conn.execute("SELECT count(*) FROM campfire_invoice").fetchone()[0] == 3


@needs_db
def test_missing_permission_names_the_scope(conn):
    with pytest.raises(pi.InvoiceError, match="invoices:read"):
        pi.refresh(conn, FakeClient(status=403), 46933, 25372277)
