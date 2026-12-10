-- S3-A: indexes for the curator proposal-review hot paths.
-- The `proposals` table itself is defined in 0001_core.sql; these are additive.
CREATE INDEX IF NOT EXISTS proposals_status_idx          ON proposals (status);
CREATE INDEX IF NOT EXISTS proposals_context_status_idx  ON proposals (context, status);
CREATE INDEX IF NOT EXISTS proposals_created_at_idx      ON proposals (created_at DESC);
-- GIN on target_refs powers the create-time dedupe lookup (target_refs @>/<@).
CREATE INDEX IF NOT EXISTS proposals_target_refs_gin     ON proposals USING gin (target_refs);
