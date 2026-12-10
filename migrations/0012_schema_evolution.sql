-- S3-C schema-evolution (alias clustering).
-- Proposals for schema entities (kind/label aliases) have STRING targets, not node
-- uuids, so add a string-keyed dedup column alongside target_refs (curator scans must
-- stay idempotent). And a trigram index so the global alias-clustering self-join over
-- canonical_keys.canonical is cheap. pg_trgm is already created in 0001.
ALTER TABLE proposals ADD COLUMN target_strings text[] NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS canonical_keys_canonical_trgm
  ON canonical_keys USING gin (canonical gin_trgm_ops);
