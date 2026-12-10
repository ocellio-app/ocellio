-- ====================================================================
-- 0030_oauth_skill_writes.sql — AUTH-04 part 2 (task 06ad32b9-2069)
--
-- An OAuth grant writes skills and agent bindings only if the person
-- ticked "Allow changing skills" at consent (owner decision 2026-11-28: "tick
-- when connecting"). Code, access and refresh token carry the choice;
-- a refresh keeps it. false = not allowed (every existing row: such a
-- connection has to be reconnected with the tick to write skills).
--
-- Purely additive: no row is changed or removed.
-- ====================================================================

ALTER TABLE oauth_auth_codes
  ADD COLUMN skill_writes boolean NOT NULL DEFAULT false;
ALTER TABLE oauth_access_tokens
  ADD COLUMN skill_writes boolean NOT NULL DEFAULT false;
ALTER TABLE oauth_refresh_tokens
  ADD COLUMN skill_writes boolean NOT NULL DEFAULT false;
