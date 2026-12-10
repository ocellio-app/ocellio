-- ====================================================================
-- 0026_principals.sql — AO1 (ADR-AO 06aef45b, plan 06afdc46 G10)
--
-- users becomes the principal table: a row is a human or an agent.
-- An agent always has a human owner and is never admin (E1, E3, E8).
-- The ceiling (ceiling_*) limits what any credential of the principal may
-- do; NULL = no ceiling (today's behaviour). A ceiling list is NULL or
-- non-empty, never empty: "empty" must never read as "everything"
-- (ADR-AO §3.2, erratum 2026-11-07).
--
-- events gets credential_kind/credential_id: which credential wrote the
-- event (G10). Nullable, old events stay untouched.
--
-- Purely additive: no row is changed or removed. Every existing user is
-- a human without owner and without ceiling.
-- ====================================================================

ALTER TABLE users
  ADD COLUMN principal_type text NOT NULL DEFAULT 'human'
    CONSTRAINT users_principal_type_chk CHECK (principal_type IN ('human', 'agent')),
  ADD COLUMN owner_id uuid REFERENCES users(id) ON DELETE RESTRICT,
  ADD COLUMN ceiling_permission text
    CONSTRAINT users_ceiling_permission_chk
      CHECK (ceiling_permission IN ('read', 'write', 'admin')),
  ADD COLUMN ceiling_contexts text[]
    CONSTRAINT users_ceiling_contexts_chk
      CHECK (ceiling_contexts IS NULL OR cardinality(ceiling_contexts) > 0),
  ADD COLUMN ceiling_kinds text[]
    CONSTRAINT users_ceiling_kinds_chk
      CHECK (ceiling_kinds IS NULL OR cardinality(ceiling_kinds) > 0);

-- agent ⇒ has an owner and is never admin; human ⇒ no owner.
ALTER TABLE users ADD CONSTRAINT users_principal_shape_chk CHECK (
  (principal_type = 'agent' AND owner_id IS NOT NULL AND is_admin = false
     AND owner_id <> id)
  OR (principal_type = 'human' AND owner_id IS NULL)
);

CREATE INDEX users_owner_idx ON users (owner_id) WHERE owner_id IS NOT NULL;

ALTER TABLE events
  ADD COLUMN credential_kind text,
  ADD COLUMN credential_id uuid;
