"""The gift acknowledgment email: an editable template, sent once, always with the receipt."""

from __future__ import annotations

import json
import re
from datetime import date

import httpx
import pytest

from app import gift_email, staff
from tests.test_drill import app_client, needs_db  # noqa: F401

pytestmark = needs_db


@pytest.fixture
def gift(app_client, monkeypatch):  # noqa: F811
    """A $1,500 gift split over two funds, with Lantern ready to send and Resend faked."""
    conn, web = app_client
    web.follow_redirects = False
    donor = conn.execute("INSERT INTO donor (kind, name, email) VALUES ('household', 'Ada & Bo <Lee>', 'ada@example.org') "
                         "RETURNING id").fetchone()[0]
    funds = [r[0] for r in conn.execute("SELECT id FROM fund WHERE number IN ('101', '102') ORDER BY number").fetchall()]
    r = web.post("/gifts/new", data={"donor_id": donor, "gift_date": "2026-12-10", "method": "check", "reference": "1",
                                     "fund_id": funds, "amount": ["1000", "500"]})
    assert r.status_code == 303, r.text
    gid = int(r.headers["location"].split("/")[2])
    web.post("/setup/letterhead", data={"org_name": "Hill School", "org_address": "1 Main St\nTown", "org_tax_id": "12-3456789"})
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    conn.execute("INSERT INTO app_setting (key, value) VALUES ('gift_email_from', 'giving@example.org')")
    sent, answer = [], {"resp": httpx.Response(200, json={"id": "abc"})}

    def handler(request):
        sent.append((dict(request.headers), json.loads(request.content)))
        if isinstance(answer["resp"], Exception):
            raise answer["resp"]
        return answer["resp"]
    web.app.state.http = httpx.Client(transport=httpx.MockTransport(handler))
    return conn, web, gid, sent, answer


def form(web, gid, **over):
    page = web.get(f"/gifts/{gid}/receipt").text
    token = re.search(r'name="token" value="([0-9a-f]{32})"', page)[1]
    return {"to": "ada@example.org", "subject": "Thanks", "body": "Dear Ada,\n\nThank you <3", "token": token, **over}


def status(conn):
    return [r[0] for r in conn.execute("SELECT status FROM gift_email ORDER BY id").fetchall()]


def test_receipt_page_drafts_from_the_template(gift):
    _, web, gid, sent, _ = gift
    page = web.get(f"/gifts/{gid}/receipt").text
    assert 'value="ada@example.org"' in page and "Thank you for your gift to Hill School" in page
    assert "$1,500.00, received on December 10, 2026" in page
    assert "the Scholarship Fund and the " in page and "Send email" in page
    assert not sent


def test_send_once_with_the_receipt_under_the_message(gift):
    conn, web, gid, sent, _ = gift
    data = form(web, gid)
    for _ in range(2):  # the same click twice
        assert web.post(f"/gifts/{gid}/email", data=data).status_code == 303
    assert len(sent) == 1 and status(conn) == ["sent"]
    headers, body = sent[0]
    assert headers["idempotency-key"].endswith(data["token"])
    assert body["from"] == '"Hill School" <giving@example.org>' and body["to"] == ["ada@example.org"]
    assert "No goods or services" in body["text"] and "Total: $1,500.00" in body["text"]
    assert "12-3456789" in body["html"] and "&lt;3" in body["html"] and "Ada &amp; Bo &lt;Lee&gt;" in body["html"]
    page = web.get(f"/gifts/{gid}/receipt").text
    assert "Send again" in page and ">Sent<" in page


@pytest.mark.parametrize("answer, expected, says", [
    (httpx.Response(403, json={"message": "The domain is not verified"}), "failed", "domain is not verified"),
    (httpx.ConnectError("no"), "failed", "nothing was sent"),
    (httpx.ReadTimeout("slow"), "unknown", "may or may not have gone"),
])
def test_what_staff_see_when_it_does_not_go(gift, answer, expected, says):
    conn, web, gid, _, a = gift
    a["resp"] = answer
    page = web.post(f"/gifts/{gid}/email", data=form(web, gid, subject="My own words"))
    assert says in page.text and "My own words" in page.text and status(conn) == [expected]


def test_bad_address_and_missing_setup_send_nothing(gift, monkeypatch):
    conn, web, gid, sent, _ = gift
    assert "isn&#39;t an email address" in web.post(f"/gifts/{gid}/email", data=form(web, gid, to="ada at home")).text
    monkeypatch.delenv("RESEND_API_KEY")
    page = web.get(f"/gifts/{gid}/receipt").text
    assert "Send email" not in page and "Open in my email app" in page and "RESEND_API_KEY" in page
    assert "can&#39;t send yet" in web.post(f"/gifts/{gid}/email", data=form(web, gid)).text
    assert not sent and status(conn) == []


def test_sample_gifts_never_send(gift):
    conn, web, gid, sent, _ = gift
    data = form(web, gid)
    conn.execute("UPDATE gift SET demo = TRUE")
    assert "Sample gifts never send email" in web.post(f"/gifts/{gid}/email", data=data).text
    assert not sent


def test_staff_edit_the_template(gift):
    _, web, gid, _, _ = gift
    t = {"subject": "Thank you, {donor}", "body": "You gave {amount}.", "from_address": "giving@example.org", "reply_to": ""}
    bad = web.post("/setup/gift-email", data={**t, "body": "Hi {doner}"})
    assert bad.status_code == 400 and "{doner}" in bad.text
    preview = web.post("/setup/gift-email", data={**t, "action": "preview"}).text
    assert "You gave $1,500.00." in preview and "You gave" not in web.get(f"/gifts/{gid}/receipt").text
    assert web.post("/setup/gift-email", data=t).status_code == 303
    assert "You gave $1,500.00." in web.get(f"/gifts/{gid}/receipt").text


def test_stock_gift_says_what_the_amount_is():
    line = {"donor": "Ada", "fund": "101 Scholarship Fund", "amount": 900, "gift_date": date(2026, 12, 1), "method": "stock",
            "stock_shares": 10, "stock_symbol": "VTI", "receipt_number": "R-1"}
    r = gift_email.receipt([line], dict.fromkeys(staff.LETTERHEAD_KEYS, ""))
    assert "10.0000 shares of VTI" in gift_email.receipt_text(r)
