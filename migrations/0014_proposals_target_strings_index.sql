-- The create-time proposal dedup (proposals.create_proposal / find_pending) and the
-- schema-evolution scan filter on target_strings with array-subset operators (@>/<@).
-- target_refs already has a GIN index (0009); its target_strings sibling did not, so
-- those lookups fell back to a seq scan that worsens as `proposals` grows. This adds the
-- matching GIN index. (The retrieval-feedback scan keys on target_refs, already covered.)
CREATE INDEX IF NOT EXISTS proposals_target_strings_gin ON proposals USING gin (target_strings);
