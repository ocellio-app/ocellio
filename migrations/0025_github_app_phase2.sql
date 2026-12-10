-- Migration 0025: GitHub App cutover (Spec 2026-09-09 §8, ADR 06aa17bc) — Phase 2.
-- Precondition (operational, verified by the owner): every tracked repo has zero repo
-- webhooks and the App is installed on all five owners, so nothing depends on the
-- legacy path any more. IF EXISTS + the guarded WHERE keep the file re-runnable.

-- 1) Revoke every legacy per-repo github source. Guarded so a re-run does not
--    re-stamp revoked_at. type stays 'github' and secret_enc stays NOT NULL —
--    0018's CHECK ((type='github' AND secret_enc IS NOT NULL AND secret_hash IS
--    NULL) OR ...) forbids clearing the ciphertext.
UPDATE webhook_sources
   SET revoked_at = now(), enabled = false
 WHERE type = 'github' AND (revoked_at IS NULL OR enabled);

-- 2) Drop the OAuth tables (0020/0021). Nothing under src/ or tests/ references
--    them; both only hold outbound FKs to users(id), no view/FK/sequence depends
--    on them, so no CASCADE — a surprise dependency must fail loudly.
DROP TABLE IF EXISTS github_connection;
DROP TABLE IF EXISTS github_oauth_app;
