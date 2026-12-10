-- ====================================================================
-- 0007_userless_login_challenge.sql — S4-parity: usernameless passkey login.
-- A usernameless (discoverable-credential) login issues a challenge BEFORE any
-- user is known — the user is resolved from the returned credential_id at
-- finish. So the 'login' challenge must be storable with no user binding.
-- The FK still enforces referential integrity for non-NULL rows (FKs ignore
-- NULL); single-use is preserved by the atomic DELETE…RETURNING consume.
-- ====================================================================
ALTER TABLE webauthn_challenges ALTER COLUMN user_id DROP NOT NULL;
