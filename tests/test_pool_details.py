"""Pool details: parsing the edit form, the expense ratio format and copying vendors from Campfire."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest

from app import staff
from app import vendors as vendor_sync

NAMES = {42: "Vanguard Group", 77: "BlackRock"}


def form(**kw):
    base = {"category": "Large Blend", "fund_inception": "1997-11-05", "share_class_inception": "2011-09-08",
            "expense_gross": "0.015", "expense_gross_asof": "2026-04-29", "expense_net": "0.015",
            "expense_net_asof": "2026-04-29", "manager_vendor_id": "42", "risk": "below_average",
            "style_box": "large_blend"}
    base.update(kw)
    return base


def test_parse_full_form():
    d = staff.parse_pool_details(form(), NAMES)
    assert d["category"] == "Large Blend"
    assert d["fund_inception"] == date(1997, 11, 5)
    assert d["expense_gross"] == Decimal("0.00015")
    assert d["manager_vendor_id"] == 42 and d["manager_name"] == "Vanguard Group"
    assert d["risk"] == "below_average" and d["style_box"] == "large_blend"


def test_parse_blank_form_clears_everything():
    d = staff.parse_pool_details({k: "" for k in form()}, NAMES)
    assert d.pop("share_method") == "adb"
    assert all(v is None for v in d.values())


@pytest.mark.parametrize("kw, msg", [
    ({"expense_gross": "abc"}, "gross expense ratio must be a percent"),
    ({"expense_net": "12"}, "between 0% and 10%"),
    ({"expense_net": "0.5", "expense_gross": "0.2"}, "can't be more than the gross"),
    ({"share_class_inception": "1990-01-01"}, "can't start before the fund"),
    ({"fund_inception": "2026-02-30"}, "real dates"),
    ({"manager_vendor_id": "999"}, "Campfire vendor list"),
    ({"risk": "extreme"}, "Morningstar risk"),
    ({"style_box": "huge_blend"}, "style box"),
])
def test_parse_errors(kw, msg):
    with pytest.raises(ValueError, match=msg):
        staff.parse_pool_details(form(**kw), NAMES)


def test_style_boxes_cover_both_grids():
    stock = {k: b for k, b in staff.STYLE_BOXES.items() if b["kind"] == "stock"}
    bond = {k: b for k, b in staff.STYLE_BOXES.items() if b["kind"] == "bond"}
    assert len(stock) == len(bond) == 9
    assert stock["large_blend"] == {"kind": "stock", "row": 0, "col": 1, "label": "Large Blend"}
    assert stock["small_growth"]["row"] == 2 and stock["small_growth"]["col"] == 2
    assert bond["high_moderate"]["label"] == "High quality, moderate rate sensitivity"


def test_percent_sign_is_accepted():
    assert staff.parse_pool_details(form(expense_net="0.010 %"), NAMES)["expense_net"] == Decimal("0.0001")


@pytest.mark.parametrize("value, text", [
    (Decimal("0.00015"), "0.015%"), (Decimal("0.0075"), "0.75%"), (Decimal("0.01"), "1.00%"), (None, "—"),
])
def test_ratio_format(value, text):
    assert staff.ratio_fmt(value) == text


class FakeClient:
    def __init__(self, pages, status=200):
        self.pages, self.status, self.calls = pages, status, []

    def get(self, path, params=None):
        self.calls.append((path, params))
        body = self.pages[len(self.calls) - 1]
        return httpx.Response(self.status, json=body)


def test_fetch_vendors_follows_cursor_pages():
    client = FakeClient([
        {"results": [{"id": 1, "name": "Vanguard Group ", "vendor_type": "vendor", "status": "ACTIVE"},
                     {"id": 2, "name": "A Donor", "vendor_type": "customer"}],
         "next": "https://api.meetcampfire.com/coa/api/vendor?cursor=abc&vendor_type=vendor"},
        {"results": [{"id": 3, "name": "BlackRock", "vendor_type": "vendor", "status": "INACTIVE"}], "next": None},
    ])
    got = vendor_sync.fetch_vendors(client)
    assert got == [{"id": 1, "name": "Vanguard Group", "status": "ACTIVE"},
                   {"id": 3, "name": "BlackRock", "status": "INACTIVE"}]
    assert client.calls[0][1]["vendor_type"] == "vendor"
    assert client.calls[1] == ("/coa/api/vendor?cursor=abc&vendor_type=vendor", None)


def test_fetch_vendors_without_permission():
    with pytest.raises(vendor_sync.VendorSyncError, match="vendors:read"):
        vendor_sync.fetch_vendors(FakeClient([{}], status=403))
