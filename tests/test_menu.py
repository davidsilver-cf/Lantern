"""Sidebar menus: Donors and Reports open onto their pages (Dave, 2027-01-01)."""

from __future__ import annotations

import re

import pytest

from tests.test_drill import app_client, needs_db  # noqa: F401

MENUS = {"donors": ["/donors", "/allocations", "/gifts", "/pledges"],
         "reports": ["/reports", "/reports/statements", "/reports/rollforward"]}


def menu(html: str, key: str) -> tuple[str, str]:
    return re.search(rf'(<details[^>]*data-menu="{key}"[^>]*>)(.*?)</details>', html, re.S).groups()


@needs_db
@pytest.mark.parametrize("key, path", [(k, p) for k, paths in MENUS.items() for p in paths])
def test_only_the_menu_with_this_page_is_open(app_client, key, path):  # noqa: F811
    _, client = app_client
    resp = client.get(path)
    assert resp.status_code == 200
    for k, paths in MENUS.items():
        tag, inside = menu(resp.text, k)
        assert re.findall(r'href="([^"]+)"', inside) == paths
        assert re.findall(r'href="([^"]+)" class="on"', inside) == ([path] if k == key else [])
        assert (" open" in tag) == ("has-on" in tag) == (k == key)


@needs_db
@pytest.mark.parametrize("path", ["/", "/funds"])
def test_menus_are_closed_elsewhere(app_client, path):  # noqa: F811
    _, client = app_client
    page = client.get(path).text
    assert f'<a href="{path}" class="on">' in page
    assert not any(" open" in menu(page, k)[0] for k in MENUS)


@needs_db
def test_rollforward_page_links_to_working_downloads(app_client):  # noqa: F811
    _, client = app_client
    page = client.get("/reports/rollforward?rf_start=2026-01-01&rf_end=2026-12-31").text
    csv = re.search(r'href="([^"]+\.csv[^"]*)"', page)[1].replace("&amp;", "&")
    assert csv == "/rollforward.csv?start=2026-01-01&end=2026-12-31"
    assert client.get(csv).headers["content-type"].startswith("text/csv")
    assert 'action="/reports/rollforward#rollforward"' in page


@needs_db
def test_sidebar_order(app_client):  # noqa: F811
    _, client = app_client
    side = re.search(r'<nav class="side">(.*?)<div class="grow">', client.get("/").text, re.S)[1]
    top = re.sub(r'(<summary>.*?</summary>).*?</details>', r"\1", side, flags=re.S)
    assert re.findall(r"<(?:a|summary)[^>]*>([^<]+)</(?:a|summary)>", top) == [
        "Dashboard", "Donors", "Funds", "Pools", "Reports", "Ready to invest", "Distributions"]
