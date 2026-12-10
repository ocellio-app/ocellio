-- Rollback of 0032_users_signin_method.sql. Not applied by the migration runner
-- (it reads only migrations/*.sql); run by hand, then delete the row
-- '0032_users_signin_method.sql' from schema_migrations so a later deploy can
-- apply the migration again. Every account falls back to the default.

ALTER TABLE users DROP COLUMN IF EXISTS signin_method;
