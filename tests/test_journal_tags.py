"""Every journal entry on a page shows the Campfire tags its lines will carry."""

from __future__ import annotations

from app import journals, posting
from tests.test_journals import conn, fund, pytestmark, valuation  # noqa: F401

def test_lines_name_the_tags_they_send(conn, valuation):  # noqa: F811
    entries = journals.build_entries(conn, valuation)
    posting.label_tags(conn, *entries)
    line = entries[0].lines[0]
    assert line.labels["fund"].startswith("101 ")
    assert line.labels["restriction"] == "With Donor Restrictions - Perpetual"
    assert (line.labels["pool"], line.labels["activity"]) == ("Pool 1", "Income")
    assert len(line.labels) == len(line.tags) == 4


def test_a_tag_that_is_not_linked_shows_as_missing(conn, valuation):  # noqa: F811
    conn.execute("UPDATE pool SET campfire_tag_id = NULL WHERE id = 1")
    conn.execute("UPDATE fund SET campfire_tag_id = NULL WHERE number = '101'")
    entries = journals.build_entries(conn, valuation)
    posting.label_tags(conn, *entries)
    labels = entries[0].lines[0].labels
    assert labels["pool"] is None and labels["fund"] is None and labels["activity"] == "Income"


def test_a_line_with_no_fund_expects_no_tags(conn):  # noqa: F811
    line = journals.Line(None, "No fund", "cash", "10100", "Cash", 1, 0, [])
    entry = journals.Entry("contribution", "Contribution", None, None, "", "", [line])
    posting.label_tags(conn, entry)
    assert line.labels == {}
