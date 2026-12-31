"""Settings, read once from environment variables (set in Render)."""

from __future__ import annotations

import os
from dataclasses import dataclass

CAMPFIRE_API_BASE = "https://api.meetcampfire.com"
CAMPFIRE_APP_BASE = "https://app.meetcampfire.com/v2"
AUTHORIZE_URL = f"{CAMPFIRE_API_BASE}/ca/oauth/authorize"
TOKEN_URL = f"{CAMPFIRE_API_BASE}/ca/oauth/token"
WHOAMI_PATH = "/users/api/get-user-permissions"

# Empty: the authorize request leaves out `scope`, so Campfire grants every permission ticked
# on the Lantern app (Dave, 2026-12-30: the revenue contract scope isn't in Lantern's list and
# its name isn't documented; the app's own permissions are the ceiling anyway). Set
# CAMPFIRE_SCOPES to a space-separated list to ask for less.
DEFAULT_SCOPES = ""


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    base_url: str
    database_url: str
    admin_token: str
    token_key: str
    scopes: str
    # Campfire's app signing secrets (whsec_...), current first, then the previous
    # one during a rotation. They verify the cf_ctx token on in-Campfire pages.
    signing_secrets: tuple[str, ...] = ()

    @property
    def campfire_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url.rstrip('/')}/oauth/callback"


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable {name}")
    return value


def load_settings() -> Settings:
    base_url = os.environ.get("APP_BASE_URL", "").strip() or os.environ.get(
        "RENDER_EXTERNAL_URL", ""
    ).strip()
    if not base_url:
        raise RuntimeError("Set APP_BASE_URL (Render sets RENDER_EXTERNAL_URL for you)")
    return Settings(
        # Optional at boot: the service must start (and pass Render's health check)
        # before the Campfire app is registered, since registration needs its URL.
        client_id=os.environ.get("CAMPFIRE_CLIENT_ID", "").strip(),
        client_secret=os.environ.get("CAMPFIRE_CLIENT_SECRET", "").strip(),
        base_url=base_url,
        database_url=_require("DATABASE_URL"),
        admin_token=_require("ADMIN_TOKEN"),
        token_key=_require("TOKEN_ENCRYPTION_KEY"),
        scopes=os.environ.get("CAMPFIRE_SCOPES", "").strip() or DEFAULT_SCOPES,
        signing_secrets=tuple(
            v for v in (
                os.environ.get("CAMPFIRE_SIGNING_SECRET", "").strip(),
                os.environ.get("CAMPFIRE_SIGNING_SECRET_PREVIOUS", "").strip(),
            ) if v
        ),
    )
