-- Instance-wide GitHub OAuth App identity (single row, id fixed to 1), set once
-- via the in-app admin settings form — NOT env vars. The client secret is
-- Fernet-encrypted at rest (same key as webhook secrets). This is the app's
-- registration identity; the per-user access tokens live in github_connection.
-- No env, no redeploy: registering the OAuth App is a one-time UI action.
CREATE TABLE IF NOT EXISTS github_oauth_app (
  id                smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  client_id         text NOT NULL,
  client_secret_enc bytea NOT NULL,
  updated_by        uuid REFERENCES users(id) ON DELETE SET NULL,
  updated_at        timestamptz NOT NULL DEFAULT now()
);
