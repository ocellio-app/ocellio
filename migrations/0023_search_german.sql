-- Migration 0023: switch search_tsv to the 'german' text-search config.
-- Why: ocellio's content is predominantly German (S5-C Wissen). The S5 analysis
-- audit found English stemming missed German inflection — a search for
-- "Verknüpfung" did not match "Verknüpfungen", "Entscheidung" not
-- "Entscheidungen", etc. (English snowball leaves German suffixes intact).
--
-- 0004 originally defined this generated column with the 'english' config
-- (0001_core.sql does NOT define search_tsv — 0004 is its sole origin). We drop
-- and re-add the generated column with 'german' so both a fresh DB and an
-- existing DB converge on German stemming. Dropping the column cascade-drops its
-- GIN index; we recreate it under the same name from 0004 (nodes_search_tsv_idx).
ALTER TABLE nodes DROP COLUMN IF EXISTS search_tsv;

ALTER TABLE nodes
  ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('german', coalesce(title, '')), 'A') ||
    setweight(to_tsvector('german', coalesce(body,  '')), 'B')
  ) STORED;

CREATE INDEX IF NOT EXISTS nodes_search_tsv_idx ON nodes USING gin (search_tsv);
