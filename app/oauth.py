"""Campfire OAuth: authorize URL, code exchange, and rotation-safe refresh.

Campfire refresh tokens are single use. Reusing an old one returns
invalid_grant and revokes every token for the connection, so a refresh
always runs inside a row lock (SELECT ... FOR UPDATE) and the new pair is
saved in the same transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
import psycopg

from .config import AUTHORIZE_URL, CAMPFIRE_API_BASE, TOKEN_URL, WHOAMI_PATH, Settings
from .crypto import TokenCipher, code_challenge, new_code_verifier, new_state

REFRESH_TOKEN_LIFETIME = timedelta(days=30)
# Refresh a little early so a long request doesn't run on an expired token.
ACCESS_TOKEN_SKEW = timedelta(minutes=5)
PENDING_TTL = timedelta(minutes=10)


class OAuthError(Exception):
    pass


class ConnectionRevoked(OAuthError):
    """The grant is gone; someone has to reconnect through /oauth/connect."""


class LoginRefused(OAuthError):
    """Log in with Campfire from a workspace that was never connected to Lantern."""


@dataclass(frozen=True)
class Authorized:
    tenant_id: int
    tenant_name: str
    purpose: str  # "connect" or "login"
    user_name: str = ""


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str
    expires_in: int
    scope: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_tokens(payload: dict) -> TokenSet:
    try:
        return TokenSet(
            access_token=payload["access_token"],
            refresh_token=payload["refresh_token"],
            expires_in=int(payload.get("expires_in", 3600)),
            scope=payload.get("scope", ""),
        )
    except KeyError as exc:
        raise OAuthError(f"Token response missing {exc.args[0]}") from exc


def begin_authorization(conn: psycopg.Connection, settings: Settings, purpose: str = "connect") -> str:
    """Store a PKCE verifier under a fresh state and return Campfire's consent URL.

    purpose "login" is "Log in with Campfire": the same consent, but the callback
    signs the person in, and only for a workspace already connected to Lantern.
    """
    if purpose not in ("connect", "login"):
        raise ValueError(purpose)
    state, verifier = new_state(), new_code_verifier()
    with conn.transaction():
        conn.execute("DELETE FROM oauth_pending WHERE created_at < %s", (_now() - PENDING_TTL,))
        conn.execute(
            "INSERT INTO oauth_pending (state, code_verifier, purpose) VALUES (%s, %s, %s)",
            (state, verifier, purpose),
        )
    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": settings.scopes,
        "state": state,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if not settings.scopes:
        del params["scope"]  # Campfire then grants all of the app's permissions
    query = urlencode(params)
    return f"{AUTHORIZE_URL}?{query}"


def _error_code(resp: httpx.Response) -> str | None:
    try:
        return resp.json().get("error")
    except ValueError:
        return None


def _token_request(http: httpx.Client, settings: Settings, data: dict) -> TokenSet:
    resp = http.post(TOKEN_URL, data=data, auth=(settings.client_id, settings.client_secret))
    if resp.status_code == 400 and _error_code(resp) == "invalid_grant":
        raise ConnectionRevoked("Campfire rejected the grant (invalid_grant)")
    if resp.status_code != 200:
        raise OAuthError(f"Token endpoint returned {resp.status_code}: {resp.text[:300]}")
    return _parse_tokens(resp.json())


def _whoami(http: httpx.Client, access_token: str) -> tuple[int, str, str]:
    resp = http.get(
        f"{CAMPFIRE_API_BASE}{WHOAMI_PATH}", headers={"Authorization": f"Bearer {access_token}"}
    )
    if resp.status_code != 200:
        raise OAuthError(f"Could not read the connected workspace ({resp.status_code})")
    body = resp.json()
    tenant = body["tenant"]
    return int(tenant["id"]), str(tenant["name"]), str(body.get("name") or body.get("email") or "")


def complete_authorization(
    conn: psycopg.Connection,
    http: httpx.Client,
    settings: Settings,
    cipher: TokenCipher,
    *,
    state: str,
    code: str,
) -> Authorized:
    """Exchange the code, find the workspace, and save the encrypted tokens.

    Authorizing again replaces the app's earlier tokens in Campfire, so a login
    saves the new pair too. A login from a workspace Lantern has never been
    connected to is refused, and nothing is saved.
    """
    with conn.transaction():
        row = conn.execute(
            "DELETE FROM oauth_pending WHERE state = %s AND created_at >= %s"
            " RETURNING code_verifier, purpose",
            (state, _now() - PENDING_TTL),
        ).fetchone()
    if row is None:
        raise OAuthError("Unknown or expired state. Start again from /oauth/connect.")

    tokens = _token_request(
        http,
        settings,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "code_verifier": row[0],
        },
    )
    tenant_id, tenant_name, user_name = _whoami(http, tokens.access_token)
    purpose = row[1]
    if purpose == "login" and conn.execute(
        "SELECT 1 FROM campfire_connection WHERE tenant_id = %s", (tenant_id,)
    ).fetchone() is None:
        raise LoginRefused(
            f"{tenant_name} isn't connected to Lantern. Sign in with the staff key and connect it first."
        )
    now = _now()
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO campfire_connection (
                tenant_id, tenant_name, scopes, access_token_enc, refresh_token_enc,
                access_expires_at, refresh_expires_at, connected_at, refreshed_at,
                revoked_at, last_error)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL)
            ON CONFLICT (tenant_id) DO UPDATE SET
                tenant_name = EXCLUDED.tenant_name,
                scopes = EXCLUDED.scopes,
                access_token_enc = EXCLUDED.access_token_enc,
                refresh_token_enc = EXCLUDED.refresh_token_enc,
                access_expires_at = EXCLUDED.access_expires_at,
                refresh_expires_at = EXCLUDED.refresh_expires_at,
                connected_at = EXCLUDED.connected_at,
                refreshed_at = NULL, revoked_at = NULL, last_error = NULL
            """,
            (
                tenant_id,
                tenant_name,
                tokens.scope,
                cipher.encrypt(tokens.access_token),
                cipher.encrypt(tokens.refresh_token),
                now + timedelta(seconds=tokens.expires_in),
                now + REFRESH_TOKEN_LIFETIME,
                now,
            ),
        )
    return Authorized(tenant_id, tenant_name, purpose, user_name)


def get_access_token(
    conn: psycopg.Connection,
    http: httpx.Client,
    settings: Settings,
    cipher: TokenCipher,
    tenant_id: int,
    *,
    force_refresh: bool = False,
) -> str:
    """Return a valid access token for the workspace, refreshing under a row lock if needed."""
    revoked: ConnectionRevoked | None = None
    with conn.transaction():
        row = conn.execute(
            """
            SELECT access_token_enc, refresh_token_enc, access_expires_at, revoked_at
            FROM campfire_connection WHERE tenant_id = %s FOR UPDATE
            """,
            (tenant_id,),
        ).fetchone()
        if row is None:
            raise ConnectionRevoked(f"Workspace {tenant_id} is not connected")
        access_enc, refresh_enc, access_expires_at, revoked_at = row
        if revoked_at is not None:
            raise ConnectionRevoked(f"Workspace {tenant_id} was revoked; reconnect it")
        if not force_refresh and access_expires_at - ACCESS_TOKEN_SKEW > _now():
            return cipher.decrypt(access_enc)

        try:
            tokens = _token_request(
                http,
                settings,
                {"grant_type": "refresh_token", "refresh_token": cipher.decrypt(refresh_enc)},
            )
        except ConnectionRevoked as exc:
            # Record it and let the transaction commit; raising inside would roll it back.
            conn.execute(
                "UPDATE campfire_connection SET revoked_at = now(), last_error = %s"
                " WHERE tenant_id = %s",
                (str(exc), tenant_id),
            )
            revoked = exc
        else:
            now = _now()
            conn.execute(
                """
                UPDATE campfire_connection SET
                    access_token_enc = %s, refresh_token_enc = %s, scopes = %s,
                    access_expires_at = %s, refresh_expires_at = %s,
                    refreshed_at = %s, last_error = NULL
                WHERE tenant_id = %s
                """,
                (
                    cipher.encrypt(tokens.access_token),
                    cipher.encrypt(tokens.refresh_token),
                    tokens.scope,
                    now + timedelta(seconds=tokens.expires_in),
                    now + REFRESH_TOKEN_LIFETIME,
                    now,
                    tenant_id,
                ),
            )
            return tokens.access_token
    assert revoked is not None
    raise revoked
