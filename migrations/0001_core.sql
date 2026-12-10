CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE events (
  seq             bigserial PRIMARY KEY,
  id              uuid NOT NULL UNIQUE,
  event_type      text NOT NULL,
  target          text NOT NULL,
  target_id       uuid NOT NULL,
  payload         jsonb NOT NULL,
  context         text NOT NULL,
  actor           text NOT NULL,
  source          text NOT NULL,
  confidence      real,
  caused_by       uuid,
  idempotency_key text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX events_target_idx ON events (target, target_id);
CREATE INDEX events_caused_by_idx ON events (caused_by);
CREATE UNIQUE INDEX events_idem_idx ON events (idempotency_key)
  WHERE idempotency_key IS NOT NULL;

CREATE TABLE nodes (
  id             uuid PRIMARY KEY,
  kind           text,
  title          text NOT NULL,
  body           text,
  properties     jsonb NOT NULL DEFAULT '{}',
  context        text NOT NULL,
  status         text NOT NULL DEFAULT 'active',
  merged_into    uuid REFERENCES nodes(id),
  confidence     real,
  version        int NOT NULL DEFAULT 1,
  created_at     timestamptz NOT NULL DEFAULT now(),
  created_by     text,
  updated_at     timestamptz NOT NULL DEFAULT now(),
  updated_by     text,
  last_event_seq bigint NOT NULL
);
CREATE INDEX nodes_updated_at_idx ON nodes (updated_at);
CREATE INDEX nodes_context_idx ON nodes (context);
CREATE INDEX nodes_kind_idx ON nodes (kind);
CREATE INDEX nodes_properties_idx ON nodes USING gin (properties);
CREATE INDEX nodes_title_trgm_idx ON nodes USING gin (title gin_trgm_ops);

CREATE TABLE edges (
  id             uuid PRIMARY KEY,
  src_id         uuid NOT NULL REFERENCES nodes(id),
  dst_id         uuid NOT NULL REFERENCES nodes(id),
  label          text NOT NULL,
  properties     jsonb NOT NULL DEFAULT '{}',
  context        text NOT NULL,
  valid_from     timestamptz NOT NULL DEFAULT now(),
  valid_to       timestamptz,
  source         text NOT NULL,
  confidence     real,
  version        int NOT NULL DEFAULT 1,
  created_at     timestamptz NOT NULL DEFAULT now(),
  created_by     text,
  last_event_seq bigint NOT NULL
);
CREATE INDEX edges_active_idx ON edges (src_id, dst_id) WHERE valid_to IS NULL;
CREATE INDEX edges_src_idx ON edges (src_id);
CREATE INDEX edges_dst_idx ON edges (dst_id);
CREATE INDEX edges_label_idx ON edges (label);

CREATE TABLE embeddings (
  node_id      uuid PRIMARY KEY REFERENCES nodes(id),
  model        text NOT NULL,
  vector       vector(1024) NOT NULL,
  content_hash text NOT NULL,
  updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE proposals (
  id          uuid PRIMARY KEY,
  action_type text NOT NULL,
  payload     jsonb NOT NULL,
  confidence  real NOT NULL,
  rationale   text,
  status      text NOT NULL DEFAULT 'pending',
  proposed_by text NOT NULL,
  target_refs uuid[] NOT NULL DEFAULT '{}',
  context     text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  decided_at  timestamptz,
  decided_by  text
);

CREATE TABLE schema_registry (
  name           text NOT NULL,
  scope          text NOT NULL,
  observed_count int NOT NULL DEFAULT 0,
  inferred_schema jsonb,
  status         text NOT NULL DEFAULT 'emerging',
  description    text,
  first_seen     timestamptz NOT NULL DEFAULT now(),
  last_seen      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (scope, name)
);

CREATE TABLE label_aliases (
  surface_form text NOT NULL,
  canonical    text NOT NULL,
  scope        text NOT NULL,
  confidence   real,
  decided_by   text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (scope, surface_form)
);

CREATE TABLE contexts (
  name        text PRIMARY KEY,
  description text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
