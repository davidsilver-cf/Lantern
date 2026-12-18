"""Settings, read once from environment variables (set in Render)."""

from __future__ import annotations

import os
from dataclasses import dataclass

CAMPFIRE_API_BASE = "https://api.meetcampfire.com"
AUTHORIZE_URL = f"{CAMPFIRE_API_BASE}/ca/oauth/authorize"
TOKEN_URL = f"{CAMPFIRE_API_BASE}/ca/oauth/token"
WHOAMI_PATH = "/users/api/get-user-permissions"

# Least privilege for the endowment engine: post journal entries, read the
# ledger, tags and statements. Override with CAMPFIRE_SCOPES if needed.
DEFAULT_SCOPES = "journal_entries:write transactions:read tags:read reports:read"


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    base_url: str
    database_url: str
    admin_token: str
    token_key: str
    scopes: str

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
        client_id=_require("CAMPFIRE_CLIENT_ID"),
        client_secret=_require("CAMPFIRE_CLIENT_SECRET"),
        base_url=base_url,
        database_url=_require("DATABASE_URL"),
        admin_token=_require("ADMIN_TOKEN"),
        token_key=_require("TOKEN_ENCRYPTION_KEY"),
        scopes=os.environ.get("CAMPFIRE_SCOPES", "").strip() or DEFAULT_SCOPES,
    )
