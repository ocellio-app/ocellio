-- Rollback of 0031_issuer_identity.sql. Not applied by the migration runner
-- (it reads only migrations/*.sql); run by hand, then delete the row
-- '0031_issuer_identity.sql' from schema_migrations so a later deploy can
-- apply the migration again. Principals that came from an issuer stay as
-- plain agent principals (they lose the pair and cannot sign in that way).

DROP INDEX IF EXISTS users_issuer_subject_uq;
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_issuer_pair_chk;
ALTER TABLE users DROP COLUMN IF EXISTS subject, DROP COLUMN IF EXISTS issuer;
