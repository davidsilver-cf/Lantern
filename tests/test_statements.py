"""Statement PDF import: the text reader on sample statements, and the Claude reader with a fake client."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import statements as stmt
from app.staff import statement_checks

FIXTURES = Path(__file__).parent / "fixtures"


def read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_custodian_statement_text_reader():
    ex = stmt.extract(read("custodian_quarterly.pdf"))
    assert ex.source == "text"
    assert ex.guess_frequency() == "quarterly"
    assert ex.form() == {"period_end": "2027-06-30", "market_value": "315824.80", "income": "2140.55",
                         "realized_gl": "3205.10", "management_fee": "766.25", "other_fees": "125.00"}
    assert ex.values["beginning_value"] == Decimal("306500.00")
    assert ex.values["unrealized_gl"] == Decimal("4870.40")


def test_manager_statement_other_wording_and_negative_realized():
    ex = stmt.extract(read("manager_monthly.pdf"))
    assert ex.guess_frequency() == "monthly"
    assert ex.values["period_end"] == date(2026, 7, 31)
    assert ex.values["realized_gl"] == Decimal("-1250.00")
    assert ex.values["income"] == Decimal("305.50")
    assert ex.values["management_fee"] == Decimal("108.33")
    assert ex.values["other_fees"] == Decimal("40.00")
    assert ex.values["market_value"] == Decimal("131217.92")
    assert ex.values["contributions"] is None


def test_scan_without_key_explains_what_is_needed():
    with pytest.raises(stmt.StatementError, match="ANTHROPIC_API_KEY"):
        stmt.extract(read("scanned.pdf"))


@pytest.mark.parametrize("data, message", [(b"", "Choose"), (b"hello", "not a PDF"),
                                           (b"%PDF" + b"0" * stmt.MAX_BYTES, "20 MB")])
def test_rejects_bad_uploads(data, message):
    with pytest.raises(stmt.StatementError, match=message):
        stmt.check_pdf(data)


class FakeMessages:
    def __init__(self, response):
        self.response, self.calls = response, []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def fake_client(stop_reason="end_turn", parsed=None):
    return SimpleNamespace(beta=SimpleNamespace(messages=FakeMessages(
        SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed))))


def test_claude_reader_sends_pdf_and_maps_fields():
    parsed = stmt.StatementFields(custodian="Northbridge", period_start="2027-04-01", period_end="2027-06-30",
                                  beginning_value=306500, income=2140.55, realized_gl=-3205.1,
                                  management_fee=-766.25, other_fees=125, market_value=309423.2,
                                  notes=["Two accounts combined"])
    client = fake_client(parsed=parsed)
    ex = stmt.extract(read("scanned.pdf"), client=client)
    call = client.beta.messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == "default"
    assert call["output_format"] is stmt.StatementFields
    doc = call["messages"][0]["content"][0]
    assert doc["type"] == "document" and doc["source"]["media_type"] == "application/pdf"
    assert ex.source == "claude" and ex.custodian == "Northbridge"
    assert ex.form()["realized_gl"] == "-3205.10"
    assert ex.form()["management_fee"] == "766.25"  # fees are always positive
    assert ex.guess_frequency() == "quarterly"
    assert ex.notes == ["Two accounts combined"]


@pytest.mark.parametrize("stop_reason, message", [("refusal", "declined"), ("max_tokens", "did not finish")])
def test_claude_reader_handles_refusal_and_cutoff(stop_reason, message):
    with pytest.raises(stmt.StatementError, match=message):
        stmt.extract(read("scanned.pdf"), client=fake_client(stop_reason=stop_reason))


def test_checks_compare_statement_with_lantern():
    ex = stmt.extract(read("custodian_quarterly.pdf"))
    result = SimpleNamespace(contributions=Decimal("500.00"), distributions=Decimal(0), unrealized=Decimal("4870.40"))
    checks = {c["label"]: c for c in statement_checks(ex, {"market_value": Decimal("306500.00")}, result)}
    assert checks["Beginning value"]["ok"]
    assert not checks["Contributions"]["ok"]  # statement shows none, Lantern has a $500 gift
    assert checks["Unrealized gain/loss"]["ok"]
    assert checks["Statement adds up"]["ok"]
