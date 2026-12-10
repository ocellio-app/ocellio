-- S3 curator event-trigger (ADR ocellio:06a20285…): a durable write-path OUTBOX.
-- A node write enqueues a row (atomically, in the same txn as the write); the
-- curator worker drains it (FOR UPDATE SKIP LOCKED) and runs the mechanics scoped
-- to that node. Survives restarts/deploys — unlike an in-process queue.
CREATE TABLE curator_queue (
  id           bigserial PRIMARY KEY,
  node_id      uuid NOT NULL REFERENCES nodes(id),
  context      text NOT NULL,
  enqueued_at  timestamptz NOT NULL DEFAULT now(),
  processed_at timestamptz
);
-- At most ONE pending trigger per node (dedupe at enqueue via ON CONFLICT).
CREATE UNIQUE INDEX curator_queue_pending_node_idx
  ON curator_queue (node_id) WHERE processed_at IS NULL;
-- Drain hot path: oldest unprocessed first.
CREATE INDEX curator_queue_unprocessed_idx
  ON curator_queue (id) WHERE processed_at IS NULL;
