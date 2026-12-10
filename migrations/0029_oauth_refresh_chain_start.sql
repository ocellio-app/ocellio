-- ====================================================================
-- 0029_oauth_refresh_chain_start.sql — AUTH-03 (task 06ad32b9-0dc3)
--
-- A refresh chain gets an absolute end (owner 2026-11-27: 90 days from the
-- consent). chain_started_at is the moment of that consent; every rotation
-- copies it, and a new refresh token never outlives chain_started_at plus
-- the cap. NULL = a token from before this migration: its next rotation
-- treats its created_at as the chain start.
--
-- Purely additive: no row is changed or removed.
-- ====================================================================

ALTER TABLE oauth_refresh_tokens
  ADD COLUMN chain_started_at timestamptz;
