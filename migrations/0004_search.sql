-- Migration 0004: add search_tsv generated column + GIN index for lexical search.
-- Column weights: title → weight A (higher rank), body → weight B.
-- GENERATED ALWAYS AS … STORED requires Postgres 12+; pgvector:pg16 satisfies this.

ALTER TABLE nodes
  ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
    setweight(to_tsvector('english', coalesce(body,  '')), 'B')
  ) STORED;

CREATE INDEX nodes_search_tsv_idx ON nodes USING gin (search_tsv);
