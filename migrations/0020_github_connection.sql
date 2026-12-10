-- Per-user GitHub OAuth connection (multi-user / RBAC-ready). Each user connects
-- their own GitHub via the "Connect GitHub" OAuth flow; the access token is
-- Fernet-encrypted at rest with the same key as webhook secrets. Managed from the
-- UI (Connect / Disconnect) — no env var, no redeploy, revocable, per user. Used
-- READ-ONLY (list the user's repos for the webhook repo dropdown); ocellio never
-- writes to GitHub.
CREATE TABLE IF NOT EXISTS github_connection (
  user_id      uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  token_enc    bytea NOT NULL,
  github_login text,
  scopes       text,
  connected_at timestamptz NOT NULL DEFAULT now()
);
