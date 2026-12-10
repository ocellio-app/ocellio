-- ====================================================================
-- 0006_share_entity.sql — S4 additive: bind a share token to one entity.
-- v1 bound a share to exactly one entity; ocellio's 0005 share_tokens
-- carried context + allowed_kinds but no node binding and no consumed_at.
-- This migration is additive: it alters no existing column.
-- ====================================================================
ALTER TABLE share_tokens
  ADD COLUMN node_id     uuid REFERENCES nodes(id) ON DELETE CASCADE,
  ADD COLUMN consumed_at timestamptz;  -- NULL = not yet consumed (one-time view)

CREATE INDEX share_tokens_node_idx ON share_tokens (node_id);
