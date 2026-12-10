-- ====================================================================
-- 0017_pending_auth.sql — v1-parity token-login onboarding (additive).
-- v1 (plexus) kept the pending-auth user id in a 5-minute cookie
-- (plexus_pending_auth); ocellio keeps the state server-side following
-- the webauthn_challenges pattern: the cookie holds an opaque pa_ token,
-- only its SHA-256 hash is stored, fixed 5-minute TTL, single-use
-- consume via DELETE … RETURNING (no renewal).
-- ====================================================================
-- UNIQUE(user_id): at most ONE live pending per user — a repeated token
-- login upserts (newest wins, the old pa_ cookie dies) and table growth
-- stays bounded by the user count.
CREATE TABLE pending_auth (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      uuid NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
  token_hash   text NOT NULL UNIQUE,   -- sha256(pa_ token); only hash stored
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL DEFAULT now() + INTERVAL '5 minutes'
);
