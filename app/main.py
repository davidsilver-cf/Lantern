"""Lantern web service: connects the endowment engine to Campfire with OAuth.

Routes
  GET /healthz          Render health check
  GET /oauth/connect    Admin only (?key=ADMIN_TOKEN): redirects to Campfire's consent screen
  GET /oauth/callback   Campfire redirects here with ?code&state
  GET /login/campfire   Log in with Campfire (only for a workspace already connected)
  GET /oauth/status     Admin only: connected workspaces, no secrets
  GET /campfire/whoami  Admin only: calls Campfire with the stored token, to prove it works

Any page opened with ?cf_ctx=<token> (Campfire's navigation page and Manage link)
signs the person in from Campfire's context token: see app/cfctx.py.

Staff screens (sign in at /login with the ADMIN_TOKEN) are in app/staff.py.
"""

from __future__ import annotations

import hmac
from html import escape
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg_pool import ConnectionPool

from . import cfctx, demo, oauth, seed, staff
from .campfire import CampfireClient
from .config import WHOAMI_PATH, load_settings
from .crypto import TokenCipher

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    pool = ConnectionPool(settings.database_url, min_size=1, max_size=5, open=True)
    with pool.connection() as conn:
        conn.execute(SCHEMA)
        seed.seed(conn)
        demo.backfill_restrictions(conn)
    app.state.settings = settings
    app.state.pool = pool
    app.state.cipher = TokenCipher(settings.token_key)
    app.state.http = httpx.Client(timeout=30)
    try:
        yield
    finally:
        app.state.http.close()
        pool.close()


app = FastAPI(title="Lantern", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(staff.router)


def _check_context(request: Request, token: str) -> dict:
    settings = request.app.state.settings
    claims = cfctx.decode(token, settings.signing_secrets, settings.client_id)
    with request.app.state.pool.connection() as conn:
        cfctx.accept(conn, claims)
    return claims


@app.middleware("http")
async def campfire_context_signin(request: Request, call_next):
    token = request.query_params.get("cf_ctx")
    if request.method != "GET" or not token:
        return await call_next(request)
    try:
        await run_in_threadpool(_check_context, request, token)
    except cfctx.InvalidContext as exc:
        return HTMLResponse(
            "<!doctype html><title>Lantern</title><body style='font-family:sans-serif;padding:2rem'>"
            "<h1>Couldn't sign you in from Campfire</h1>"
            f"<p>{escape(str(exc))}. Reload the page in Campfire to get a fresh link.</p></body>",
            status_code=401,
        )
    # Drop the token from the address and sign in with a cookie that works
    # inside Campfire's frame (third-party context).
    rest = [(k, v) for k, v in request.query_params.multi_items() if k != "cf_ctx"]
    url = request.url.path + ("?" + urlencode(rest) if rest else "")
    resp = RedirectResponse(url, status_code=303)
    # Written by hand: Starlette's partitioned=True needs Python 3.14.
    resp.headers.append(
        "set-cookie",
        f"{staff.COOKIE}={staff.session_value(request.app.state.settings.admin_token)}; "
        "Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=None; Partitioned",
    )
    return resp


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "favicon.ico", media_type="image/x-icon")


@app.exception_handler(staff.NeedsLogin)
def needs_login(request: Request, exc: staff.NeedsLogin) -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(httpx.TransportError)
def campfire_unreachable(request: Request, exc: httpx.TransportError) -> HTMLResponse:
    """Campfire timed out or dropped the connection. Say so, and whether the request may have gone through."""
    sent = request.method == "POST" and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
    came_from = urlsplit(request.headers.get("referer", ""))
    back = came_from.path if came_from.netloc == request.url.netloc and came_from.path.startswith("/") \
        and not came_from.path.startswith("//") else "/"
    return staff.render(request, "campfire_down.html", status_code=502, sent=sent, back=back, nav=None)


def require_admin(
    request: Request,
    key: str | None = Query(default=None),
    x_admin_token: str | None = Header(default=None),
) -> None:
    if staff.is_staff(request):
        return
    supplied = key or x_admin_token or ""
    if not hmac.compare_digest(supplied, app.state.settings.admin_token):
        raise HTTPException(status_code=401, detail="Admin token required")


def require_campfire_app() -> None:
    if not app.state.settings.campfire_configured:
        raise HTTPException(
            status_code=503,
            detail="Campfire app not configured: set CAMPFIRE_CLIENT_ID and CAMPFIRE_CLIENT_SECRET",
        )


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "campfire_app_configured": app.state.settings.campfire_configured}


@app.get("/oauth/connect", dependencies=[Depends(require_admin)])
def connect() -> RedirectResponse:
    require_campfire_app()
    with app.state.pool.connection() as conn:
        url = oauth.begin_authorization(conn, app.state.settings)
    return RedirectResponse(url, status_code=302)


@app.get("/login/campfire")
def login_with_campfire(request: Request):
    """Log in with Campfire: Campfire's consent screen, then back to /oauth/callback."""
    if not app.state.settings.campfire_configured:
        return staff.render(request, "login.html", status_code=503,
                            error="Log in with Campfire isn't set up yet. Use the staff key.")
    with app.state.pool.connection() as conn:
        url = oauth.begin_authorization(conn, app.state.settings, purpose="login")
    return RedirectResponse(url, status_code=302)


@app.get("/oauth/callback", response_class=HTMLResponse)
def callback(
    request: Request, code: str | None = None, state: str | None = None, error: str | None = None
):
    if error:
        raise HTTPException(status_code=400, detail=f"Campfire returned an error: {error}")
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state")
    require_campfire_app()
    try:
        with app.state.pool.connection() as conn:
            done = oauth.complete_authorization(
                conn,
                app.state.http,
                app.state.settings,
                app.state.cipher,
                state=state,
                code=code,
            )
    except oauth.LoginRefused as exc:
        return staff.render(request, "login.html", status_code=403, error=str(exc))
    except oauth.OAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if done.purpose == "login":
        resp = RedirectResponse("/", status_code=303)
        staff.set_staff_cookie(resp, request)
        return resp
    # tenant_name comes from Campfire; escape it before putting it in HTML.
    return HTMLResponse(
        f"<h1>Connected</h1><p>Lantern is connected to Campfire workspace "
        f"<b>{escape(done.tenant_name)}</b> (id {done.tenant_id}). You can close this tab.</p>"
    )


@app.get("/oauth/status", dependencies=[Depends(require_admin)])
def status() -> list[dict]:
    with app.state.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT tenant_id, tenant_name, scopes, access_expires_at, refresh_expires_at,
                   connected_at, refreshed_at, revoked_at, last_error
            FROM campfire_connection ORDER BY connected_at
            """
        ).fetchall()
    keys = [
        "tenant_id", "tenant_name", "scopes", "access_expires_at", "refresh_expires_at",
        "connected_at", "refreshed_at", "revoked_at", "last_error",
    ]
    return [dict(zip(keys, row)) for row in rows]


def campfire_client(tenant_id: int) -> CampfireClient:
    def provider(force: bool) -> str:
        with app.state.pool.connection() as conn:
            return oauth.get_access_token(
                conn, app.state.http, app.state.settings, app.state.cipher, tenant_id,
                force_refresh=force,
            )

    return CampfireClient(app.state.http, provider)


@app.get("/campfire/whoami", dependencies=[Depends(require_admin)])
def whoami(tenant_id: int) -> dict:
    try:
        resp = campfire_client(tenant_id).get(WHOAMI_PATH)
    except oauth.ConnectionRevoked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"Campfire returned {resp.status_code}")
    tenant = resp.json().get("tenant", {})
    return {"tenant": {"id": tenant.get("id"), "name": tenant.get("name")}}
