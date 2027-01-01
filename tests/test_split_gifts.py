"""Money split across funds is one gift wherever gifts are listed or counted (Dave, 2026-12-31)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal as D

from app import pledge_edit, staff
from tests.test_drill import app_client, needs_db, tile, total_row  # noqa: F401
from tests.test_pledge_payments import by_hand, pledge  # noqa: F401

pytestmark = needs_db


def rows_with(page: str, text: str) -> list[str]:
    return [r for r in re.findall(r"<tr.*?</tr>", page, re.S) if text in r]


def test_split_gift_is_one_gift_everywhere(pledge):  # noqa: F811
    conn, web, pid, funds, _ = pledge
    today = date.today()
    donation = by_hand(conn, web, pid, funds, day=today.isoformat())
    gift = staff.one(conn, "SELECT donor_id, receipt_number FROM gift WHERE id = %s", (donation,))
    donor, receipt = gift["donor_id"], gift["receipt_number"]

    for path in (f"/donors/{donor}", "/gifts", f"/donors/{donor}/statement?year={today.year}"):
        listed = rows_with(web.get(path).text, receipt)
        assert len(listed) == 1, path
        assert "$12,500.00" in listed[0] and listed[0].count("$6,250.00") == 2, path
        assert "101 " in listed[0] and "105 " in listed[0], path

    page = web.get(f"/donors/{donor}").text
    year = rows_with(page, f"/statement?year={today.year}\"")[0]
    assert '<td class="num">1</td><td class="num">$12,500.00</td>' in year
    assert "$12,500.00 given" in page

    page = web.get("/gifts").text
    assert "Total (<span data-count>1</span>)" in page and "$12,500.00" in total_row(page)

    home = web.get("/").text
    assert tile(home, "Gifts this year")[1] == "$12,500.00" and '<div class="note">1 gift</div>' in home
    assert "1 gift not posted yet" in home
    assert len([r for r in rows_with(home, f"/donors/{donor}") if "$12,500.00" in r]) == 1

    page = web.get("/reports").text
    assert tile(page, "Gifts")[1] == "1" and "Average $12,500.00" in page
    assert "counts in each of them, and once in the total" in page
    for by, counts in (("fund", ["1", "1", "1"]), ("donor", ["1", "1"])):
        lines = web.get(f"/reports/giving.csv?by={by}").text.strip().splitlines()
        assert [ln.rsplit(",", 1)[1] for ln in lines[1:]] == counts, by

    assert pledge_edit.paid(conn, pid) == (1, D("12500.00"))
    # A fund's own page still shows only its share.
    page = web.get(f"/funds/{funds[0]}").text
    assert tile(page, "Lifetime gifts")[1] == "$6,250.00" and "1 gift from 1 donor" in page


def test_recent_gifts_keeps_eight_whole_gifts(pledge):  # noqa: F811
    conn, web, pid, funds, _ = pledge
    for day in range(1, 10):
        by_hand(conn, web, pid, funds, ("10", "20"), f"2026-11-{day:02d}")
    home = web.get("/").text
    shown = [r for r in rows_with(home, "$30.00") if "2026-11-" in r]
    assert len(shown) == 8 and "2026-11-01" not in home


def test_split_stock_gift_shows_its_shares_once(pledge):  # noqa: F811
    conn, web, pid, funds, _ = pledge
    donor = conn.execute("SELECT donor_id FROM pledge WHERE id = %s", (pid,)).fetchone()[0]
    r = web.post("/gifts/new", data={"donor_id": donor, "gift_date": "2026-11-05", "method": "stock", "stock_symbol": "VTI",
                                     "stock_shares": "40", "fund_id": funds, "amount": ["6000", "4000"]})
    assert r.status_code == 303, r.text
    page = web.get(f"/donors/{donor}/statement?year=2026").text
    assert page.count("sh VTI") == 1 and "40.0 sh VTI" in page.replace("40.0000", "40.0")


def test_receipt_and_statement_have_a_print_button(pledge):  # noqa: F811
    """Dave read "Print or save as PDF" on the receipt but couldn't find the button (2027-01-01)."""
    conn, web, pid, funds, _ = pledge
    today = date.today()
    donation = by_hand(conn, web, pid, funds, day=today.isoformat())
    donor = staff.one(conn, "SELECT donor_id FROM gift WHERE id = %s", (donation,))["donor_id"]
    for path in (f"/gifts/{donation}/receipt", f"/donors/{donor}/statement?year={today.year}"):
        page = web.get(path).text
        assert '<button class="btn" onclick="window.print()">Print or save as PDF</button>' in page, path
        assert page.count("Print or save as PDF") == 1, path
