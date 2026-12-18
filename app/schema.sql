-- OAuth state for the Campfire connection. Safe to run on every start.

CREATE TABLE IF NOT EXISTS oauth_pending (
    state          TEXT PRIMARY KEY,
    code_verifier  TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per Campfire workspace (tenant) this engine is connected to.
CREATE TABLE IF NOT EXISTS campfire_connection (
    tenant_id          BIGINT PRIMARY KEY,
    tenant_name        TEXT NOT NULL,
    scopes             TEXT NOT NULL,
    access_token_enc   TEXT NOT NULL,
    refresh_token_enc  TEXT NOT NULL,
    access_expires_at  TIMESTAMPTZ NOT NULL,
    refresh_expires_at TIMESTAMPTZ NOT NULL,
    connected_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    refreshed_at       TIMESTAMPTZ,
    revoked_at         TIMESTAMPTZ,
    last_error         TEXT
);
