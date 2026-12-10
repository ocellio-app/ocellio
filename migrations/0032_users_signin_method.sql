-- ====================================================================
-- 0032_users_signin_method.sql — sign-in method per account (task 06b18320)
--
-- Owner 2026-12-08: with a passkey the login page leads with the passkey and
-- folds the token field away; configurable in Sign-in & security, plus a red
-- "Passkey only" option. Decision "passt. go": the setting belongs to the
-- account (1A); "Passkey only" is allowed with one passkey after a warning (2B).
--   NULL               = default: passkey first once a passkey exists
--   'passkey_first'    = passkey first, token folded away
--   'passkey_or_token' = both shown, as before
--   'passkey_only'     = a token cannot start a web sign-in (env admin token
--                        excepted as the emergency key)
--
-- Purely additive: no row is changed or removed.
-- ====================================================================

ALTER TABLE users
  ADD COLUMN signin_method text
  CHECK (signin_method IN ('passkey_first', 'passkey_or_token', 'passkey_only'));
