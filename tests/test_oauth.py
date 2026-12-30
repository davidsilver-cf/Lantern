"""OAuth flow tests against a real Postgres and a mocked Campfire.

Set TEST_DATABASE_URL to run the database tests, for example
postgresql://lantern@localhost:5432/lantern_test
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import psycopg
import pytest

from app import oauth
from app.campfire import CampfireClient
from app.config import Settings
from app.crypto import TokenCipher, code_challenge

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")

SETTINGS = Settings(
    client_id="cid",
    client_secret="csecret",
    base_url="https://lantern.example.com",
    database_url=DB_URL or "",
    admin_token="admin",
    token_key="k",
    scopes="journal_entries:write tags:read",
)
CIPHER = TokenCipher("k")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


class FakeCampfire:
    """Token endpoint with single-use refresh tokens, plus the whoami endpoint."""

    def __init__(self) -> None:
        self.n = 0
        self.valid_refresh: set[str] = set()
        self.token_calls: list[dict] = []

    def _issue(self) -> dict:
        self.n += 1
        refresh = f"cfr_{self.n}"
        self.valid_refresh.add(refresh)
        return {
            "access_token": f"cfa_{self.n}",
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "journal_entries:write tags:read",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ca/oauth/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_calls.append(form)
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json=self._issue())
            if form["refresh_token"] in self.valid_refresh:
                self.valid_refresh.discard(form["refresh_token"])
                return httpx.Response(200, json=self._issue())
            return httpx.Response(400, json={"error": "invalid_grant"})
        if request.url.path == "/users/api/get-user-permissions":
            return httpx.Response(200, json={"tenant": {"id": 46933, "name": "DS - Lantern"}})
        return httpx.Response(404)


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS oauth_pending, campfire_connection, cf_ctx_seen")
        c.execute(SCHEMA)
        yield c


@pytest.fixture
def fake():
    return FakeCampfire()


@pytest.fixture
def http(fake):
    with httpx.Client(transport=httpx.MockTransport(fake.handler)) as client:
        yield client


def _connect(conn, http) -> None:
    url = oauth.begin_authorization(conn, SETTINGS)
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["redirect_uri"] == "https://lantern.example.com/oauth/callback"
    assert q["code_challenge_method"] == "S256"
    verifier = conn.execute(
        "SELECT code_verifier FROM oauth_pending WHERE state = %s", (q["state"],)
    ).fetchone()[0]
    assert code_challenge(verifier) == q["code_challenge"]
    done = oauth.complete_authorization(conn, http, SETTINGS, CIPHER, state=q["state"], code="abc")
    assert (done.tenant_id, done.tenant_name, done.purpose) == (46933, "DS - Lantern", "connect")


def test_code_challenge_matches_rfc7636_example():
    # RFC 7636 appendix B.
    assert (
        code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_cipher_round_trip_and_ciphertext_hides_token():
    enc = CIPHER.encrypt("cfa_secret")
    assert "cfa_secret" not in enc
    assert CIPHER.decrypt(enc) == "cfa_secret"


@needs_db
def test_connect_stores_encrypted_tokens_and_sends_verifier(conn, http, fake):
    _connect(conn, http)
    access_enc, refresh_enc = conn.execute(
        "SELECT access_token_enc, refresh_token_enc FROM campfire_connection"
    ).fetchone()
    assert "cfa_" not in access_enc and "cfr_" not in refresh_enc
    assert fake.token_calls[0]["code_verifier"]
    # The state is single use.
    assert conn.execute("SELECT count(*) FROM oauth_pending").fetchone()[0] == 0


@needs_db
def test_unknown_state_is_rejected(conn, http):
    with pytest.raises(oauth.OAuthError):
        oauth.complete_authorization(conn, http, SETTINGS, CIPHER, state="nope", code="abc")


@needs_db
def test_fresh_token_is_reused_without_refresh(conn, http, fake):
    _connect(conn, http)
    assert oauth.get_access_token(conn, http, SETTINGS, CIPHER, 46933) == "cfa_1"
    assert len(fake.token_calls) == 1


@needs_db
def test_expired_token_refreshes_and_rotates(conn, http, fake):
    _connect(conn, http)
    conn.execute(
        "UPDATE campfire_connection SET access_expires_at = %s",
        (datetime.now(timezone.utc) - timedelta(minutes=1),),
    )
    assert oauth.get_access_token(conn, http, SETTINGS, CIPHER, 46933) == "cfa_2"
    assert fake.token_calls[-1] == {"grant_type": "refresh_token", "refresh_token": "cfr_1"}
    # Next forced refresh must use the rotated token, never cfr_1 again.
    assert oauth.get_access_token(conn, http, SETTINGS, CIPHER, 46933, force_refresh=True) == "cfa_3"
    assert fake.token_calls[-1]["refresh_token"] == "cfr_2"


@needs_db
def test_invalid_grant_marks_connection_revoked(conn, http, fake):
    _connect(conn, http)
    fake.valid_refresh.clear()
    with pytest.raises(oauth.ConnectionRevoked):
        oauth.get_access_token(conn, http, SETTINGS, CIPHER, 46933, force_refresh=True)
    revoked_at, last_error = conn.execute(
        "SELECT revoked_at, last_error FROM campfire_connection"
    ).fetchone()
    assert revoked_at is not None and "invalid_grant" in last_error
    # And it stays revoked without calling Campfire again.
    calls = len(fake.token_calls)
    with pytest.raises(oauth.ConnectionRevoked):
        oauth.get_access_token(conn, http, SETTINGS, CIPHER, 46933)
    assert len(fake.token_calls) == calls


def test_client_refreshes_once_on_401_and_backs_off_on_429():
    seen = []
    replies = iter([httpx.Response(401), httpx.Response(429, headers={"Retry-After": "2"}),
                    httpx.Response(200, json={"ok": True})])

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return next(replies)

    forced = []

    def provider(force: bool) -> str:
        forced.append(force)
        return "new" if force else "old"

    slept = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as h:
        resp = CampfireClient(h, provider, sleep=slept.append).get(
            "/coa/api/transaction", headers={"X-Test": "1"}
        )
    assert resp.json() == {"ok": True}
    assert seen == ["Bearer old", "Bearer new", "Bearer new"]
    assert slept == [2.0]
    assert json.dumps(forced) == "[false, true, true]"


def _login(conn, http):
    url = oauth.begin_authorization(conn, SETTINGS, purpose="login")
    state = parse_qs(urlparse(url).query)["state"][0]
    return oauth.complete_authorization(conn, http, SETTINGS, CIPHER, state=state, code="abc")


@needs_db
def test_login_refused_for_a_workspace_never_connected(conn, http):
    with pytest.raises(oauth.LoginRefused, match="isn't connected"):
        _login(conn, http)
    # Nothing saved, state used up.
    assert conn.execute("SELECT count(*) FROM campfire_connection").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM oauth_pending").fetchone()[0] == 0


@needs_db
def test_login_for_connected_workspace_saves_the_new_tokens(conn, http):
    _connect(conn, http)
    before = conn.execute("SELECT refresh_token_enc FROM campfire_connection").fetchone()[0]
    done = _login(conn, http)
    assert (done.purpose, done.tenant_id) == ("login", 46933)
    after = conn.execute("SELECT refresh_token_enc FROM campfire_connection").fetchone()[0]
    assert CIPHER.decrypt(after) != CIPHER.decrypt(before)


@needs_db
def test_scope_is_left_out_when_none_is_set_so_campfire_grants_the_apps_permissions(conn):
    from dataclasses import replace
    from urllib.parse import parse_qs, urlsplit

    from app.config import DEFAULT_SCOPES

    assert DEFAULT_SCOPES == ""
    url = oauth.begin_authorization(conn, replace(SETTINGS, scopes=""))
    assert "scope" not in parse_qs(urlsplit(url).query)
    url = oauth.begin_authorization(conn, SETTINGS)
    assert parse_qs(urlsplit(url).query)["scope"] == ["journal_entries:write tags:read"]
