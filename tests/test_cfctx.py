"""Sign-in from Campfire's context token (cf_ctx)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import psycopg
import pytest

from app import cfctx

SECRET = "whsec_test"
DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")
SCHEMA = (Path(__file__).parent.parent / "app" / "schema.sql").read_text()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make(secret: str = SECRET, alg: str = "HS256", **over) -> str:
    now = int(time.time())
    claims = {"iss": "campfire", "aud": "cid", "jti": f"j{time.time_ns()}", "iat": now,
              "exp": now + 300, "customer_id": 46933, "user_id": 7, "surface": "nav"}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    head = b64(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    sig = b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def test_valid_token():
    claims = cfctx.decode(make(), (SECRET,), "cid")
    assert claims["customer_id"] == 46933


def test_previous_secret_still_accepted():
    assert cfctx.decode(make("whsec_old"), (SECRET, "whsec_old"), "cid")


@pytest.mark.parametrize("token,msg", [
    (make("whsec_wrong"), "bad signature"),
    (make(alg="none"), "unexpected algorithm"),
    (make(exp=int(time.time()) - 120), "expired"),
    (make(aud="someone-else"), "wrong audience"),
    (make(iss="evil"), "wrong issuer"),
    (make(jti=None), "missing jti"),
    (make(surface="row_menu"), "not a page"),
    ("not-a-token", "malformed"),
])
def test_rejects(token, msg):
    with pytest.raises(cfctx.InvalidContext, match=msg):
        cfctx.decode(token, (SECRET,), "cid")


def test_no_secret_configured():
    with pytest.raises(cfctx.InvalidContext, match="CAMPFIRE_SIGNING_SECRET"):
        cfctx.decode(make(), (), "cid")


@pytest.fixture
def conn():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS cf_test CASCADE")
        c.execute("CREATE SCHEMA cf_test")
        c.execute("SET search_path TO cf_test")
        c.execute(SCHEMA)
        c.execute("""INSERT INTO campfire_connection (tenant_id, tenant_name, scopes,
                     access_token_enc, refresh_token_enc, access_expires_at, refresh_expires_at)
                     VALUES (46933, 'DS - Lantern', 's', 'a', 'r', now(), now())""")
        yield c
        c.execute("DROP SCHEMA cf_test CASCADE")


@needs_db
def test_accept_once_then_replay_refused(conn):
    claims = cfctx.decode(make(), (SECRET,), "cid")
    cfctx.accept(conn, claims)
    with pytest.raises(cfctx.InvalidContext, match="already used"):
        cfctx.accept(conn, claims)


@needs_db
def test_unconnected_or_revoked_workspace_refused(conn):
    with pytest.raises(cfctx.InvalidContext, match="not connected"):
        cfctx.accept(conn, cfctx.decode(make(customer_id=999), (SECRET,), "cid"))
    conn.execute("UPDATE campfire_connection SET revoked_at = now()")
    with pytest.raises(cfctx.InvalidContext, match="not connected"):
        cfctx.accept(conn, cfctx.decode(make(), (SECRET,), "cid"))


@needs_db
def test_page_signs_in_with_frame_cookie(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("DATABASE_URL", DB_URL + ("&" if "?" in DB_URL else "?") + "options=-csearch_path%3Dcf_test")
    for k, v in {"ADMIN_TOKEN": "admin", "TOKEN_ENCRYPTION_KEY": "k", "APP_BASE_URL": "https://lantern.example.com",
                 "CAMPFIRE_CLIENT_ID": "cid", "CAMPFIRE_CLIENT_SECRET": "cs",
                 "CAMPFIRE_SIGNING_SECRET": SECRET}.items():
        monkeypatch.setenv(k, v)
    with TestClient(app, base_url="https://testserver") as client:
        # Without a token, the dashboard asks for the staff sign-in.
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        # The sign-in page offers Log in with Campfire, which goes to Campfire's consent.
        assert "Log in with Campfire" in client.get("/login").text
        go = client.get("/login/campfire", follow_redirects=False)
        assert go.status_code == 302 and "/ca/oauth/authorize?" in go.headers["location"]

        token = make()
        r = client.get(f"/funds?cf_ctx={token}&x=1", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/funds?x=1"
        cookie = r.headers["set-cookie"].lower()
        for part in ("samesite=none", "secure", "partitioned", "httponly"):
            assert part in cookie
        assert client.get("/funds", follow_redirects=False).status_code == 200

        # The same token can't be used twice.
        replay = client.get(f"/funds?cf_ctx={token}", follow_redirects=False)
        assert replay.status_code == 401
        assert "already used" in replay.text
