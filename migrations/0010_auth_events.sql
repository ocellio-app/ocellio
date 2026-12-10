-- C4/C5: auth/security event log. The `events` table only holds node/edge
-- mutations (target/target_id NOT NULL uuid); auth events (login, oauth, token,
-- session, rate-limit, mcp_request) have no node/edge and live here instead.
CREATE TABLE auth_events (
  seq         bigserial PRIMARY KEY,
  id          uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  event_type  text NOT NULL,
  user_id     uuid REFERENCES users(id) ON DELETE SET NULL,  -- nullable (anon failures)
  actor       text,                          -- raw actor when no user_id ('public','client_<prefix>')
  context     text,
  ip          inet,
  user_agent  text,
  source      text NOT NULL DEFAULT 'web',   -- 'web' | 'mcp' | 'oauth'
  outcome     text NOT NULL DEFAULT 'success' CHECK (outcome IN ('success', 'failure')),
  detail      jsonb NOT NULL DEFAULT '{}',
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX auth_events_created_idx ON auth_events (created_at DESC);
CREATE INDEX auth_events_type_idx    ON auth_events (event_type);
CREATE INDEX auth_events_user_idx    ON auth_events (user_id);
CREATE INDEX auth_events_outcome_idx ON auth_events (outcome) WHERE outcome = 'failure';
