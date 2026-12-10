-- ====================================================================
-- 0027_oauth_granted_by.sql — AO4 (ADR-AO 06aef45b §3.6, task 06aef496-3a46)
--
-- OAuth "act as agent": at consent a human may pick one of their own
-- agents. Code, access and refresh token then carry user_id = the agent
-- and granted_by = the human who consented. NULL = the human acted as
-- themselves (every existing row).
--
-- Purely additive: no row is changed or removed.
-- ====================================================================

ALTER TABLE oauth_auth_codes
  ADD COLUMN granted_by uuid REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE oauth_access_tokens
  ADD COLUMN granted_by uuid REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE oauth_refresh_tokens
  ADD COLUMN granted_by uuid REFERENCES users(id) ON DELETE CASCADE;

CREATE INDEX oauth_access_tokens_granted_by_idx
  ON oauth_access_tokens (granted_by) WHERE granted_by IS NOT NULL;
