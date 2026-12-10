-- ====================================================================
-- 0031_issuer_identity.sql — agents from an identity issuer (koseki S1-07)
--
-- An agent created at an identity issuer (koseki) arrives with the pair
-- (iss, sub): the issuer's origin and its agent id (agt_…). The pair is the
-- agent's identity in ocellio: a principal is found by it, never by name.
--
-- issuer and subject are set together or not at all, only on agent
-- principals, and the pair is unique. Purely additive: no row changes.
-- Rollback: migrations/rollback/0031_issuer_identity.sql (only while no
-- principal carries a pair, or after deactivating those principals).
-- ====================================================================

ALTER TABLE users
  ADD COLUMN issuer text,
  ADD COLUMN subject text;

ALTER TABLE users ADD CONSTRAINT users_issuer_pair_chk CHECK (
  (issuer IS NULL) = (subject IS NULL)
  AND (issuer IS NULL OR principal_type = 'agent')
);

CREATE UNIQUE INDEX users_issuer_subject_uq ON users (issuer, subject)
  WHERE issuer IS NOT NULL;
