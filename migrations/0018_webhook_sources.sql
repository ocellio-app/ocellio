-- Frontend-managed webhook sources (replaces the single env-var GitHub config).
CREATE TABLE webhook_sources (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name             text NOT NULL,
  slug             text NOT NULL UNIQUE,
  type             text NOT NULL CHECK (type IN ('github','generic')),
  secret_enc       bytea,            -- github: Fernet ciphertext of the HMAC secret
  secret_hash      text,             -- generic: sha256(whk_ token)
  scope_permission text NOT NULL DEFAULT 'write'
                   CHECK (scope_permission IN ('read','write','admin')),
  scope_contexts   text[],
  scope_kinds      text[],
  target_context   text NOT NULL,
  enabled          boolean NOT NULL DEFAULT true,
  created_by       uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  last_used_at     timestamptz,
  revoked_at       timestamptz,
  CHECK ( (type='github'  AND secret_enc  IS NOT NULL AND secret_hash IS NULL)
       OR (type='generic' AND secret_hash IS NOT NULL AND secret_enc  IS NULL) )
);
CREATE UNIQUE INDEX wh_secret_hash_idx ON webhook_sources (secret_hash)
  WHERE secret_hash IS NOT NULL;
CREATE INDEX wh_active_slug_idx ON webhook_sources (slug)
  WHERE revoked_at IS NULL AND enabled;
