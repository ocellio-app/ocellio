-- Link a webhook source to a project node (soft-ref; no FK — nodes are archivable).
ALTER TABLE webhook_sources ADD COLUMN project_id uuid;
CREATE INDEX wh_project_idx ON webhook_sources (project_id) WHERE project_id IS NOT NULL;
