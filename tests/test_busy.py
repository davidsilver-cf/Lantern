"""Buttons show they were clicked, and the outcome is spelled out (Dave, 2026-12-30)."""

from __future__ import annotations

import httpx
import pytest

from app import main, staff
from tests.test_drill import app_client, needs_db  # noqa: F401
from tests.test_pledge_contracts import make_pledge


class Down:
    def __init__(self, exc):
        self.exc = exc

    def get(self, *args, **kwargs):
        raise self.exc

    post = get


@needs_db
def test_pledge_page_keeps_the_contract_result(app_client):  # noqa: F811
    conn, client = app_client
    pid = make_pledge(conn)
    assert "/static/busy.js" in client.get("/").text
    conn.execute("UPDATE pledge SET campfire_contract_error = 'Campfire refused.' WHERE id = %s", (pid,))
    assert "The last try didn't finish. Campfire refused." in client.get(f"/pledges/{pid}").text
    conn.execute("UPDATE pledge SET campfire_contract_number = 'CTR-0000002' WHERE id = %s", (pid,))
    page = client.get(f"/pledges/{pid}").text
    assert "Linked to CTR-0000002" in page and "last try" not in page
    conn.execute("UPDATE pledge SET campfire_contract_id = 4242 WHERE id = %s", (pid,))
    page = client.get(f"/pledges/{pid}").text
    assert "Contract CTR-0000002 (id 4242) in Campfire" in page and "last try" not in page


@needs_db
@pytest.mark.parametrize("exc, says", [(httpx.ReadTimeout("slow"), "can&#39;t tell|can't tell"),
                                       (httpx.ConnectError("down"), "couldn&#39;t reach|couldn't reach")])
def test_posting_while_campfire_is_down_says_so(app_client, monkeypatch, exc, says):  # noqa: F811
    conn, client = app_client
    pid = make_pledge(conn)
    monkeypatch.setattr(main, "campfire_client", lambda tenant: Down(exc))
    monkeypatch.setattr(staff, "connected_tenant_entity", lambda conn: (1, 2))
    resp = client.post(f"/pledges/{pid}/post", headers={"referer": f"https://testserver/pledges/{pid}"})
    assert resp.status_code == 502
    assert any(s in resp.text for s in says.split("|"))
    assert f'href="/pledges/{pid}"' in resp.text
