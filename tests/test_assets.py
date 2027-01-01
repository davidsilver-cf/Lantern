"""Pages link styles and scripts by content, so a release never shows with old ones (Dave, 2027-01-01)."""

from __future__ import annotations

import re
from pathlib import Path

from app import staff
from tests.test_drill import app_client, needs_db  # noqa: F401

APP = Path(staff.__file__).parent


def test_address_changes_with_the_contents(monkeypatch, tmp_path):
    (tmp_path / "static").mkdir()
    css = tmp_path / "static" / "style.css"
    monkeypatch.setattr(staff, "__file__", str(tmp_path / "staff.py"))
    seen = []
    for text in ("a {}", "b {}", "a {}"):
        css.write_text(text)
        seen.append(staff.asset.__wrapped__("style.css"))
    assert seen[0] == seen[2] != seen[1]


def test_no_template_links_a_style_or_script_without_it():
    for page in (APP / "templates").glob("*.html"):
        assert not re.search(r"/static/[\w.-]+\.(css|js)", page.read_text()), page.name


@needs_db
def test_pages_link_files_that_load(app_client):  # noqa: F811
    _, client = app_client
    for path in ("/", "/login"):
        links = re.findall(r'(?:src|href)="(/static/[^"]+\.(?:css|js)[^"]*)"', client.get(path, follow_redirects=False).text)
        assert links
        for link in links:
            assert re.search(r"\?v=[0-9a-f]{10}$", link) and client.get(link).status_code == 200
