-- ====================================================================
-- 0005_auth.sql — Auth tables for ocellio S2-C
-- All eight core auth tables: users, personal_tokens, oauth_clients,
-- oauth_auth_codes, oauth_access_tokens, user_sessions, passkeys,
-- share_tokens — plus oauth_refresh_tokens and webauthn_challenges
-- needed for full OAuth2/PKCE and WebAuthn flows (S2-C-2/3).
-- AUTH-2 fix: no users.token_hash column — no legacy unscoped fallback.
-- ====================================================================

-- USERS — human identities only; agents authenticate with pt_ tokens
CREATE TABLE users (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name         text NOT NULL,
  email        text UNIQUE NOT NULL,
  is_admin     boolean NOT NULL DEFAULT false,
  is_active    boolean NOT NULL DEFAULT true,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
  -- NO token_hash column (AUTH-2 fix: no legacy unscoped fallback)
);

-- PASSKEYS — per-user WebAuthn credentials (multiple allowed)
CREATE TABLE passkeys (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id        uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  credential_id  text NOT NULL UNIQUE,           -- base64url, from browser
  public_key     bytea NOT NULL,                 -- CBOR-encoded public key
  sign_count     bigint NOT NULL DEFAULT 0,
  transports     text[] NOT NULL DEFAULT '{}',   -- ["internal","usb",...]
  created_at     timestamptz NOT NULL DEFAULT now(),
  last_used_at   timestamptz
);
CREATE INDEX passkeys_user_idx ON passkeys (user_id);

-- WEBAUTHN_CHALLENGES — DB-persisted challenges (multi-worker safe)
-- Replaces in-memory Map from v1 which breaks with multiple workers.
CREATE TABLE webauthn_challenges (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  purpose      text NOT NULL,    -- 'register' | 'login' | 'stepup:<action>'
  challenge    text NOT NULL,
  expires_at   timestamptz NOT NULL DEFAULT now() + INTERVAL '5 minutes'
);
CREATE INDEX wc_user_purpose_idx ON webauthn_challenges (user_id, purpose);

-- USER_SESSIONS — dashboard cookie sessions (st_ prefix)
CREATE TABLE user_sessions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id       uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash    text NOT NULL UNIQUE,  -- sha256(st_ token)
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_active   timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL DEFAULT now() + INTERVAL '8 hours',
  revoked_at    timestamptz,
  created_ip    inet,
  user_agent    text
);
CREATE INDEX sessions_user_idx ON user_sessions (user_id);

-- PERSONAL_TOKENS — primary agent credential; pt_ prefix
CREATE TABLE personal_tokens (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id          uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash       text NOT NULL UNIQUE,   -- sha256(pt_ token); only hash stored
  label            text,
  scope_permission text NOT NULL DEFAULT 'write'
                   CHECK (scope_permission IN ('read', 'write', 'admin')),
  scope_contexts   text[],           -- NULL = unrestricted
  scope_kinds      text[],           -- NULL = unrestricted
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz,
  revoked_at       timestamptz,
  last_used_at     timestamptz
);
CREATE INDEX pt_user_idx ON personal_tokens (user_id);
-- UNIQUE on token_hash above already creates a btree index (no separate index needed).
-- Partial index on revoked_at to speed active-token lookups.
CREATE INDEX pt_active_idx ON personal_tokens (token_hash)
  WHERE revoked_at IS NULL;

-- OAUTH_CLIENTS — DCR (RFC 7591) registered clients
CREATE TABLE oauth_clients (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  client_id                  text NOT NULL UNIQUE,   -- client_ + base62
  client_name                text NOT NULL,
  redirect_uris              text[] NOT NULL,
  grant_types                text[] NOT NULL DEFAULT '{"authorization_code","refresh_token"}',
  response_types             text[] NOT NULL DEFAULT '{"code"}',
  token_endpoint_auth_method text NOT NULL DEFAULT 'none',
  created_at                 timestamptz NOT NULL DEFAULT now(),
  created_ip                 inet,
  created_ua                 text
);

-- OAUTH_AUTH_CODES — one-time, 10-minute TTL
CREATE TABLE oauth_auth_codes (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code_hash        text NOT NULL UNIQUE,   -- sha256(code_ token)
  client_id        uuid NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
  user_id          uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  redirect_uri     text NOT NULL,
  code_challenge   text NOT NULL,          -- S256 PKCE challenge
  scope_permission text NOT NULL DEFAULT 'write'
                   CHECK (scope_permission IN ('read', 'write')),
  scope_contexts   text[],                 -- captured from consent form (AUTH-1 fix)
  scope_kinds      text[],                 -- captured from consent form (AUTH-1 fix)
  resource         text NOT NULL,          -- RFC 8707 resource indicator
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz NOT NULL DEFAULT now() + INTERVAL '10 minutes',
  consumed_at      timestamptz             -- NULL = not yet used
);

-- OAUTH_ACCESS_TOKENS — short-lived (1h); ot_ prefix
CREATE TABLE oauth_access_tokens (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  token_hash       text NOT NULL UNIQUE,  -- sha256(ot_ token)
  client_id        uuid NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
  user_id          uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  scope_permission text NOT NULL DEFAULT 'write'
                   CHECK (scope_permission IN ('read', 'write')),
  -- AUTH-1 fix: real scope_contexts/scope_kinds always populated from auth code
  scope_contexts   text[],                -- NULL = unrestricted within user's contexts
  scope_kinds      text[],
  resource         text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz NOT NULL DEFAULT now() + INTERVAL '1 hour',
  revoked_at       timestamptz,
  last_used_at     timestamptz
);
CREATE INDEX oat_active_idx ON oauth_access_tokens (token_hash)
  WHERE revoked_at IS NULL;

-- OAUTH_REFRESH_TOKENS — long-lived (30d), rotated on use; or_ prefix
CREATE TABLE oauth_refresh_tokens (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  token_hash       text NOT NULL UNIQUE,  -- sha256(or_ token)
  client_id        uuid NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
  user_id          uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  scope_permission text NOT NULL DEFAULT 'write'
                   CHECK (scope_permission IN ('read', 'write')),
  scope_contexts   text[],
  scope_kinds      text[],
  resource         text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz NOT NULL DEFAULT now() + INTERVAL '30 days',
  revoked_at       timestamptz,
  superseded_by    uuid REFERENCES oauth_refresh_tokens(id)  -- rotation chain
);
CREATE INDEX ort_active_idx ON oauth_refresh_tokens (token_hash)
  WHERE revoked_at IS NULL;

-- SHARE_TOKENS — read-only public links; sh_ prefix
CREATE TABLE share_tokens (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  token_hash     text NOT NULL UNIQUE,  -- sha256(sh_ token)
  user_id        uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  label          text,
  context        text,                  -- NULL = must be rejected at enforcement
  allowed_kinds  text[],               -- NULL = all non-secret kinds
  expires_at     timestamptz,          -- NULL = permanent
  created_at     timestamptz NOT NULL DEFAULT now(),
  revoked_at     timestamptz,
  last_used_at   timestamptz
);
