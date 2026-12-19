"""Sign-in from Campfire's context token (cf_ctx).

Campfire opens Lantern's navigation page inside a frame and its Manage link in a
new tab, adding ?cf_ctx=<token>. The token is an HS256 JWT signed with the app's
signing secret (whsec_...), valid for five minutes. When it checks out, Lantern
signs the person in with a cookie a cross-site frame accepts (SameSite=None;
Secure; Partitioned), since browsers drop Lantern's normal cookie there.

Checks, per Campfire's app extension guide: signature against the current or
previous secret; exp, iat, jti, aud, iss required; aud = our client ID;
iss = "campfire"; each jti used once. Lantern also requires that the token's
customer_id is a workspace connected to Lantern and that the surface is the
navigation page or the Manage link.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone

SURFACES = {"nav", "manage"}
LEEWAY = 30  # seconds of clock skew allowed


class InvalidContext(Exception):
    pass


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def decode(token: str, secrets: tuple[str, ...], client_id: str, now: float | None = None) -> dict:
    """Verify the token and return its claims, or raise InvalidContext."""
    if not secrets:
        raise InvalidContext("CAMPFIRE_SIGNING_SECRET is not set")
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(head_b64))
        claims = json.loads(_b64(body_b64))
        sig = _b64(sig_b64)
    except Exception:
        raise InvalidContext("malformed token") from None
    if header.get("alg") != "HS256":
        raise InvalidContext("unexpected algorithm")
    signed = f"{head_b64}.{body_b64}".encode()
    if not any(
        hmac.compare_digest(hmac.new(s.encode(), signed, hashlib.sha256).digest(), sig)
        for s in secrets
    ):
        raise InvalidContext("bad signature")
    for claim in ("exp", "iat", "jti", "aud", "iss"):
        if claims.get(claim) in (None, ""):
            raise InvalidContext(f"missing {claim}")
    now = time.time() if now is None else now
    if not isinstance(claims["exp"], (int, float)) or claims["exp"] + LEEWAY < now:
        raise InvalidContext("expired")
    if not isinstance(claims["iat"], (int, float)) or claims["iat"] - LEEWAY > now:
        raise InvalidContext("issued in the future")
    aud = claims["aud"]
    if client_id not in (aud if isinstance(aud, list) else [aud]):
        raise InvalidContext("wrong audience")
    if claims["iss"] != "campfire":
        raise InvalidContext("wrong issuer")
    if claims.get("surface") not in SURFACES:
        raise InvalidContext("not a page Lantern signs in from")
    return claims


def accept(conn, claims: dict) -> None:
    """Workspace must be connected, and the token unused. Records the jti."""
    found = conn.execute(
        "SELECT 1 FROM campfire_connection WHERE tenant_id::text = %s AND revoked_at IS NULL",
        (str(claims.get("customer_id", "")),),
    ).fetchone()
    if not found:
        raise InvalidContext("workspace is not connected to Lantern")
    conn.execute("DELETE FROM cf_ctx_seen WHERE expires_at < now()")
    cur = conn.execute(
        "INSERT INTO cf_ctx_seen (jti, expires_at) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (str(claims["jti"]), datetime.fromtimestamp(claims["exp"] + LEEWAY, tz=timezone.utc)),
    )
    if cur.rowcount != 1:
        raise InvalidContext("token already used")
