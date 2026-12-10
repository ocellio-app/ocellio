-- Migration 0024: GitHub App integration (Spec 2026-09-09, Phase 1 — additive only).
-- One GitHub App per ocellio instance (created via the manifest flow), its
-- installations/repos as learned from webhook events, and one github_pushes row
-- per (delivery, project) as the "sign of life" for every push. Legacy tables
-- (webhook_sources github rows, github_connection, github_oauth_app) stay
-- untouched until Phase 2 (0025). IF NOT EXISTS keeps the file re-runnable.

-- Single-row app identity. webhook_secret_enc is Fernet ciphertext under
-- OCELLIO_WEBHOOK_ENC_KEY (same key as webhook_sources.secret_enc). PEM and
-- client_secret from the manifest conversion are discarded, never stored.
CREATE TABLE IF NOT EXISTS github_app (
  id                 smallint PRIMARY KEY CHECK (id = 1),
  app_id             bigint NOT NULL,
  slug               text NOT NULL,
  name               text NOT NULL,
  html_url           text NOT NULL,
  owner_login        text,
  webhook_secret_enc bytea NOT NULL,          -- Fernet (OCELLIO_WEBHOOK_ENC_KEY)
  ping_received_at   timestamptz,
  created_by         uuid,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);

-- One row per installation of the app on a GitHub account. Foreign installs of
-- the public app are recorded too (visible on the admin page) but never act.
CREATE TABLE IF NOT EXISTS github_installations (
  installation_id      bigint PRIMARY KEY,
  account_login        text NOT NULL,
  account_type         text,
  repository_selection text NOT NULL CHECK (repository_selection IN ('all','selected')),
  suspended_at         timestamptz,
  deleted_at           timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);

-- Repos known from installation(_repositories) events and learned from pushes.
CREATE TABLE IF NOT EXISTS github_repos (
  full_name       text PRIMARY KEY CHECK (full_name ~ '^[^/[:space:]]+/[^/[:space:]]+$'),
  installation_id bigint NOT NULL REFERENCES github_installations(installation_id),
  added_at        timestamptz NOT NULL DEFAULT now(),
  removed_at      timestamptz,
  last_push_at    timestamptz,
  last_push_ref   text
);

-- One row per (delivery, project): the feed's "GitHub pushte n Commits" line.
-- project_id NULL = unassigned push (admin page only, purged after 7 days).
-- NULLS NOT DISTINCT so an unassigned redelivery is a duplicate as well.
CREATE TABLE IF NOT EXISTS github_pushes (
  id                bigserial PRIMARY KEY,
  delivery_id       text NOT NULL,
  project_id        uuid,                     -- NULL = nicht zugeordnet (Soft-Ref, kein FK)
  repo              text NOT NULL,
  ref               text NOT NULL,
  branch            text NOT NULL,
  is_default_branch boolean NOT NULL,
  before_sha        text,
  after_sha         text,
  compare_url       text,
  pusher            text,
  forced            boolean NOT NULL DEFAULT false,
  commit_count      int NOT NULL,
  commits           jsonb NOT NULL,           -- max 50: {sha, short_sha, title, url, author, at, refs[]}
  received_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (delivery_id, project_id)
);
CREATE INDEX IF NOT EXISTS github_pushes_project_idx  ON github_pushes (project_id, received_at DESC);
CREATE INDEX IF NOT EXISTS github_pushes_received_idx ON github_pushes (received_at DESC);
