-- ====================================================================
-- 0028_users_locale.sql — UI language per account (task 06b09311)
--
-- owner 2026-11-27: English is the default UI language, German is a choice
-- in the settings and on the login page. NULL = no choice = English.
-- Only the software language: content keeps the language it was written in.
--
-- Purely additive: no row is changed or removed.
-- ====================================================================

ALTER TABLE users
  ADD COLUMN locale text CHECK (locale IN ('en', 'de'));
