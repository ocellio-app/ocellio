from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OCELLIO_")

    database_url: str = "postgresql://ocellio:ocellio@localhost:5432/ocellio"
    pool_min_size: int = 1
    pool_max_size: int = 10
    # Per-command timeout (seconds) applied to every pooled query. Without it a
    # query on a silently-dead connection (failover / NAT-idle drop / firewall)
    # awaits forever, pinning a pool slot until the whole pool is exhausted and
    # the app hangs with no error (prod-audit HIGH). asyncpg lets a call-site
    # override this via timeout= for the rare legitimately-long operation
    # (backup / rebuild / index build), so we do NOT set a global server-side
    # statement_timeout that would cap those.
    pool_command_timeout: float = 30.0
    sidecar_url: str = "http://localhost:8000"

    # WebAuthn Relying Party configuration (anti-phishing: server-fixed, not from request Host).
    # Override via env vars: OCELLIO_RP_ID, OCELLIO_RP_NAME, OCELLIO_RP_ORIGIN.
    rp_id: str = "localhost"
    rp_name: str = "ocellio"
    rp_origin: str = "http://localhost:8080"

    # Embedding: use the deterministic StubEmbedder instead of the real sidecar.
    # Set OCELLIO_STUB_SIDECAR=true for local/test deployments without the inference
    # sidecar running.
    stub_sidecar: bool = False

    # App security: session signing key (used by cookie/session middleware).
    # Set via OCELLIO_SECRET_KEY in production.
    secret_key: str = ""

    # Admin bootstrap: SHA-256 hex digest of the admin pt_ token.
    # If set at startup and no users exist, an admin user + token are created.
    # Set via OCELLIO_ADMIN_TOKEN_HASH.  Never store the plaintext here.
    admin_token_hash: str = ""

    # POST /admin/db-reset wipes graph, event log and audit for good. Off unless a
    # dev/test instance opts in with OCELLIO_ADMIN_DB_RESET_ENABLED=true (a52):
    # without a tested backup one leaked token must not be able to delete it all.
    admin_db_reset_enabled: bool = False

    # Migration guard (a58): before pending migrations touch an existing
    # database, the backup sidecar must deliver a fresh encrypted dump
    # (requested through _backup_requests). On by default; only a local stack
    # without the backup sidecar switches it off. Timeout in seconds.
    migration_backup_required: bool = True
    migration_backup_timeout_s: int = 600

    # POST /admin/auth-reset wipes every user, token, passkey, OAuth grant and
    # share link. Off unless an instance opts in with
    # OCELLIO_ADMIN_AUTH_RESET_ENABLED=true (a57): one leaked admin token must
    # not be able to lock everybody out. Recovery without it: SQL in the
    # container, or set the flag for one deploy and remove it right after.
    admin_auth_reset_enabled: bool = False

    # Strict-Transport-Security max-age in seconds on every response (a52).
    # None = derived: one year when rp_origin is https, else off. 0 = off.
    hsts_max_age: int | None = None

    # Release identity surfaced at GET /health (version visibility per deploy).
    # git_sha: an explicit OCELLIO_GIT_SHA wins; otherwise SOURCE_COMMIT, which
    # some hosting platforms write per deploy into the environment of every
    # compose service. Never reference SOURCE_COMMIT in a compose file — a
    # platform may then store a variable of the same name that shadows the
    # per-deploy value for good (D12: /health froze on one commit for four weeks).
    # release is an optional human tag (OCELLIO_RELEASE), else derived as v<version>.
    git_sha: str = Field(
        default="unknown",
        validation_alias=AliasChoices("OCELLIO_GIT_SHA", "SOURCE_COMMIT"),
    )
    release: str = ""

    # Embedding worker tuning (Deployment slice tunes these).
    worker_interval: float = 5.0
    worker_batch: int = 32
    # Cap the per-node text (title + body + properties) sent to the sidecar
    # /embed endpoint. Prevents a single huge node from OOM-ing the
    # memory-limited inference container. Keep <= the sidecar's max_item_chars
    # so a truncated payload always clears the sidecar cap (prod-audit medium).
    embed_max_chars: int = 100_000
    # Stall fix 2026-11-20 (task 06b009fd): a batch is also bounded by its
    # total characters, and the background worker waits longer than the
    # interactive query path (CPU-only sidecar; one 8k-token text can take
    # tens of seconds). A failing item no longer blocks the rest.
    embed_batch_chars: int = 24_000
    worker_embed_timeout: float = 300.0
    worker_retry_after: float = 1800.0

    # Auth rate limiting (C6, in-process / single-worker). Login: 5 / 10 min;
    # OAuth /authorize: 30 / 10 min (mirrors v1 rate_limit.ts call-site config).
    login_rate_limit: int = 5
    login_rate_window: float = 600.0
    # Passkey login/begin (AUTH-06): unauthenticated and it writes a challenge
    # row, so it gets its own per-IP budget. Separate from the login budget:
    # one sign-in already spends two login hits (token step + passkey finish),
    # and a retried prompt must not lock a person out.
    passkey_begin_rate_limit: int = 20
    passkey_begin_rate_window: float = 600.0
    # Authorize is browser-facing: a single consent flow re-renders the GET
    # several times (login round-trips), so the window is generous.
    oauth_authorize_rate_limit: int = 90
    oauth_authorize_rate_window: float = 600.0
    # Wave 1 #8 (v1 oauth.ts): register 10/h, token 60/10 min — per client IP.
    oauth_register_rate_limit: int = 10
    oauth_register_rate_window: float = 3600.0
    oauth_token_rate_limit: int = 60
    oauth_token_rate_window: float = 600.0
    # AUTH-03 (owner 2026-11-27: "90 days"): a refresh chain ends this many days after
    # the consent; then the app has to ask for consent again.
    oauth_refresh_chain_max_days: int = 90
    # AUTH-04: redirect hosts the consent calls a known AI app (a host or any
    # subdomain, comma-separated). Every other host gets a warning and needs
    # a second confirmation. localhost is always "an app on this computer".
    oauth_known_redirect_hosts: str = "claude.ai,claude.com,mistral.ai"
    # Task 06aca2a7 (owner 2026-11-28: "180 days"): auth_events older than this
    # are deleted once a day by the curator worker. 0 = keep everything.
    auth_events_retention_days: int = 180
    # FR-5: "report" prints the edges under old relation names at worker start;
    # "apply" rewrites them once (only with the owner's go, owner 2026-11-28).
    relation_alias_cleanup: str = "report"
    # a48 (task 06aca122, D07): /mcp per client IP, checked before the 401
    # challenge and any token lookup; /api/search (⌘K palette) per signed-in
    # user. Generous for agents and typing — a flood or a token spray gets 429.
    mcp_rate_limit: int = 600
    mcp_rate_window: float = 60.0
    search_rate_limit: int = 240
    search_rate_window: float = 60.0
    # Log one auth_events row per MCP tool call (C5). Disable to cut write volume.
    audit_mcp_requests: bool = True

    # Identity issuer (koseki S1-07, contract: koseki docs/integration-guide.md).
    # Agents created at the issuer sign in with its credentials (kst_…). Without
    # identity_issuer_url everything stays as it is. With it, every value below
    # is required: a half configuration logs an error and keeps the mode off.
    identity_issuer_url: str = ""         # the issuer's origin, e.g. https://koseki.example
    identity_client_id: str = ""          # this service's id at the issuer
    identity_client_secret: str = ""      # its service key (ksk_…), env only
    identity_owner_email: str = ""        # the local person who owns the issuer's agents
    # Rights ceiling of a new agent from the issuer: read or write, and comma
    # lists of contexts and kinds; "*" means all, on purpose. Never a default.
    identity_ceiling_permission: str = ""
    identity_ceiling_contexts: str = ""
    identity_ceiling_kinds: str = ""
    identity_timeout_s: float = 3.0
    # Only bearer tokens with this prefix go to the issuer (koseki: kst_); every
    # other token is ocellio's own business and never leaves the service.
    identity_token_prefix: str = "kst_"

    # Curator event-trigger (ADR ocellio:06a20285): write-path outbox + worker.
    # When enabled, a node write enqueues a curator trigger (curator_queue) atomically
    # and fires a NOTIFY; the worker LISTENs and drains the mechanics scoped to that
    # node within milliseconds. The fallback interval is only a safety-net poll for
    # notifications missed while the worker was down (not the primary latency path).
    curator_trigger_enabled: bool = True
    curator_worker_fallback_interval: float = 30.0

    # S3-B LLM relation-naming (opt-in, OFF by default). When enabled AND an API key
    # is set, the linking mechanic names the real relation via an LLM instead of a
    # weak `mentions`; otherwise behaviour is unchanged. Fail-soft on any error.
    # llm_api_key follows the secret_key convention: empty default, env-only, never
    # logged or written to a node/proposal.
    llm_relation_naming_enabled: bool = False
    llm_api_key: str = ""
    llm_api_url: str = "https://api.anthropic.com/v1/messages"
    llm_model: str = "claude-haiku-4-5-20251001"
    llm_timeout: float = 8.0

    # S3-C schema-evolution (alias clustering, opt-in, OFF by default). A periodic
    # global scan proposes label/kind spelling-variant aliases (pending/admin). Never
    # touches contexts. Alias drift is slow, so an hourly cadence is plenty.
    curator_schema_evolution_enabled: bool = False
    curator_schema_interval: float = 3600.0
    # Trgm bar for alias candidates — coarse/noisy (see schema_evolution.py); tune in prod.
    curator_alias_sim_threshold: float = 0.58

    # S3-D retrieval-feedback (co-retrieval → weak links, opt-in, OFF by default). When
    # enabled, search records which active nodes it returns together (per context) into
    # co_retrieval, and a periodic global scan proposes a weak `mentions` link for
    # frequently co-retrieved BUT unlinked pairs (pending/admin). INERT until real
    # retrieval traffic accrues — recording is best-effort and never breaks search.
    curator_retrieval_feedback_enabled: bool = False
    curator_retrieval_interval: float = 3600.0
    curator_retrieval_min_count: int = 3
    curator_retrieval_topk: int = 5  # how many top hits per result set form co-retrieval pairs

    # S3 promotion (registry governance: emerging → established proposals). ON by
    # default — deliberate divergence from the other scans' opt-in OFF defaults:
    # purely mechanical (no LLM/external deps), stages pending/admin-only proposals,
    # and only flips an informational registry status (no node/edge is touched).
    curator_promotion_enabled: bool = True
    curator_promotion_interval: float = 3600.0
    curator_promotion_min_count: int = 10

    # S5-P2 curator inbox governance (ADR 2026-08-01). Link-proposals are no longer
    # human-decided: a candidate with confidence >= curator_link_auto_threshold is
    # auto-applied (status 'auto_applied', the weak `mentions` edge is created
    # immediately and stays fully reversible via event-sourced revert); a candidate
    # BELOW the threshold is dropped, not staged. Merges/promotes remain human-gated.
    # Disable via OCELLIO_CURATOR_AUTO_APPLY_LINKS=false → links stage as pending (legacy).
    curator_auto_apply_links: bool = True
    curator_link_auto_threshold: float = 0.80
    # Pending proposals older than this many days expire automatically (0 = off,
    # curator/worker.py:run_expiry_forever — always wired in _periodic_tasks, the
    # ttl_days<=0 check IS the off-switch). See ADR 2026-08-01, Entscheidung 3.
    curator_proposal_ttl_days: int = 30

    # Transactional mail via the Postal HTTP API (ocellio.mail; foundation for
    # the magic-link login). postal_api_key follows the secret_key convention:
    # empty default, env-only, never logged. Mail stays disabled (send_mail
    # raises MailNotConfiguredError) until all three values are set.
    # Env: OCELLIO_POSTAL_URL, OCELLIO_POSTAL_API_KEY, OCELLIO_MAIL_FROM.
    postal_url: str = ""
    postal_api_key: str = ""
    mail_from: str = ""  # e.g. 'ocellio <noreply@example.org>'
    mail_timeout: float = 10.0

    # Webhook source management (DB-backed, replaces single-secret env config).
    # Fernet key for encrypting github HMAC secrets at rest (env OCELLIO_WEBHOOK_ENC_KEY).
    webhook_enc_key: str = ""
    # Hard cap on active (enabled, non-revoked) webhook sources.
    max_webhook_sources: int = 50
    # A github source whose most-recent push is older than this many days is shown
    # as "connected_stale" instead of "connected" (env OCELLIO_WEBHOOK_STALE_DAYS).
    webhook_stale_days: int = 14
    # Hard cap on inbound webhook request body size (bytes). A larger Content-Length
    # (or actual buffered body) is rejected 413 before/after reading, guarding against
    # a memory-exhaustion DoS (prod-audit MEDIUM). Env OCELLIO_WEBHOOK_MAX_BODY_BYTES.
    webhook_max_body_bytes: int = 1_000_000

    # GitHub App webhook (Spec 2026-09-09 §4/§6.2). POST /hooks/github receives ALL
    # pushes of every installation (GitHub sends up to 2048 commits per payload), so
    # it gets its own, larger body cap; /hooks/generic stays at webhook_max_body_bytes.
    # Env OCELLIO_GITHUB_APP_MAX_BODY_BYTES.
    github_app_max_body_bytes: int = 5_000_000
    # Per-minute rate limit for POST /hooks/github, applied twice: per client IP
    # BEFORE the body is read, and per installation_id AFTER the HMAC check (so a
    # foreign installation of the public app cannot crowd out ours).
    # Env OCELLIO_GITHUB_APP_RATE_LIMIT.
    github_app_rate_limit: int = 600


settings = Settings()
