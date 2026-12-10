CREATE EXTENSION IF NOT EXISTS unaccent;

CREATE TABLE canonical_keys (
  scope     text NOT NULL,            -- 'context' | 'kind' | 'label'
  key       text NOT NULL,            -- canonical_key(canonical)
  canonical text NOT NULL,            -- the stored display value
  PRIMARY KEY (scope, key)
);
CREATE INDEX canonical_keys_scope_idx ON canonical_keys (scope);
