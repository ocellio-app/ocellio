-- S3-D retrieval-feedback: co-retrieval signal — which active nodes are returned
-- together by search/RAG. Pairs stored canonically (a_id < b_id) per context with a
-- running count. The curator periodically proposes a weak link for frequently
-- co-retrieved BUT unlinked pairs (usage-relatedness embeddings/titles miss).
CREATE TABLE co_retrieval (
  a_id      uuid NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
  b_id      uuid NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
  context   text NOT NULL,
  count     int NOT NULL DEFAULT 0,
  last_seen timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (a_id, b_id, context),
  CHECK (a_id < b_id)
);
CREATE INDEX co_retrieval_count_idx ON co_retrieval (count DESC) WHERE count > 0;
