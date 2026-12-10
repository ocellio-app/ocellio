-- ====================================================================
-- 0008_passkey_device_name.sql — S4-B/W2: human-friendly passkey label.
-- v1's /passkeys page showed a "Device" column (User-Agent at enrolment time).
-- Additive; nullable (existing passkeys show "—").
-- ====================================================================
ALTER TABLE passkeys ADD COLUMN device_name text;
