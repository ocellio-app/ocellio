<p align="center">
  <img src="src/ocellio/web/static/ocellio-mark.svg" width="96" height="96" alt="ocellio logo">
</p>

<h1 align="center">ocellio</h1>

A self-improving, agent-first knowledge graph on PostgreSQL + pgvector, with an event-sourced core, a soft-typed/emergent graph model, and an LLM "curator" that consolidates, links, and refines the graph over time (Karpathy LLM-wiki framing).

> *ocellus* (pl. *ocelli*) — a simple eye/eyespot. A graph that perceives and refines its own structure.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/entry-decision-dark.png">
    <img src="docs/images/entry-decision.png" width="860" alt="An entry in ocellio: a decision with what it supersedes, its neighbourhood graph and its provenance">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/graph-dark.png">
    <img src="docs/images/graph.png" width="860" alt="The graph view: projects as clusters, what has moved since the last visit, and time travel">
  </picture>
</p>

<p align="center"><sub>Demo data. Light or dark follows your GitHub theme.</sub></p>

## Self-hosting quickstart

Step by step, including the agent prompt: [docs/quickstart.md](docs/quickstart.md).

You need Docker with Compose v2. With semantic search (the default) plan for
3–4 GB of RAM and a one-time ~2.5 GB model download; without it, 1 GB is
enough.

```bash
git clone https://github.com/ocellio-app/ocellio.git && cd ocellio
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
docker compose up -d
docker compose logs app | grep "setup code"
```

1. **First admin.** Open <http://localhost:8080/bootstrap>, paste the setup
   code from the log, and register a passkey (Touch ID, Face ID, Windows
   Hello or a security key). The code works once, for 24 hours, and stops
   working when the first passkey exists; a restart prints a fresh one while
   the setup is open.
2. **Sign in later** with **Sign in with passkey** on `/login`.
3. **First agent.** *Settings → Agents & apps → Create an agent*. The token
   (`pt_…`) is shown once.
4. **Connect an MCP client** to `http://localhost:8080/mcp` with the header
   `Authorization: Bearer pt_…`. Clients that sign in with OAuth (for example
   claude.ai custom connectors) need a public HTTPS address, see below.
5. **Agent prompt.** Copy a prompt from *Settings → Agent prompts* into the
   agent's instructions, so it loads its context, searches before it answers
   and saves what it learns.

**Without embeddings** (small machines): word search only, including
character search for Chinese and Japanese.

```bash
docker compose -f docker-compose.yml -f docker-compose.stub.yml up -d
```

**HTTPS and other machines.** Passkeys work on `localhost` or over HTTPS
only. Put a TLS reverse proxy (Caddy, Traefik, nginx) in front of port 8080
and set in `.env`: `OCELLIO_PUBLIC_ORIGIN=https://ocellio.example.org` and
`OCELLIO_RP_ID=ocellio.example.org`. Then `docker compose up -d` again.

**Backups.** The `backup` service dumps the database every hour, encrypted
with [age](https://age-encryption.org), and keeps 48 hours in the `backups`
volume; the app also asks it for a fresh dump before every database
migration. Without your own key (`OCELLIO_BACKUP_AGE_RECIPIENTS` in `.env`)
it creates one next to the dumps — copy it somewhere safe, restores need it:

```bash
docker compose cp backup:/backup/selfhost/backup-key.txt ./ocellio-backup-key.txt
```

**Update:** `git pull && docker compose up -d --build`.

**Admin token (optional).** Instead of the setup code you can set
`OCELLIO_ADMIN_TOKEN_HASH` (SHA-256 of a `pt_…` token) in `.env`. That token
is the emergency key for the `/admin/*` endpoints; what it can and cannot do:
[SECURITY.md](SECURITY.md#admin-token).

## Status

**Beta.** The web UI speaks English and German; content stays in the language
it was written in. Breaking changes are still possible before 1.0.

## What's inside

| Part | What it does |
|---|---|
| Event-sourced core | Every change appends an immutable event and updates the `nodes`/`edges` projection in one transaction, with optimistic locking, merge and revert. |
| Canonicalization | Kinds, relations and contexts are normalized on write (case, aliases, inverse relations). |
| Retrieval | Hybrid search: lexical (with character search for Chinese and Japanese) plus pgvector embeddings (BGE-M3) and rerank. |
| MCP server | 20 tools for agents, scoped per token (contexts, kinds, read/write), secrets never readable; the handshake tells agents how to start. |
| Auth | Passkeys (WebAuthn), personal and agent tokens, OAuth 2 with PKCE for MCP clients, sessions. |
| Web UI | Pulse, knowledge, projects, entity pages with markdown, graph view with time travel, proposals review, settings, audit. Writes go through MCP and agents. |
| Curator | Consolidation, auto-linking and promotion run by default and only stage proposals for review; relation naming, schema evolution and retrieval feedback are opt-in. Every applied proposal can be reverted. |
| GitHub | Commits link to nodes through `Refs:` / `Closes:` trailers (one GitHub App per instance). |
| Backups | Hourly encrypted dumps with age, plus a fresh dump before every migration. |

## Architecture

```mermaid
flowchart TB
    agents["AI agents<br/>(MCP clients)"]
    people["People<br/>(browser)"]
    gh["GitHub and other<br/>webhook senders"]

    subgraph app["app (FastAPI)"]
        direction TB
        mcp["MCP server<br/>/mcp"]
        web["Web UI + REST API<br/>passkeys, OAuth 2 + PKCE"]
        hooks["Webhooks<br/>/hooks/*"]
        core["Core service layer<br/>command → event → projection<br/>in one transaction"]
        search["Retrieval<br/>lexical + vector → RRF → rerank"]
    end

    subgraph db["PostgreSQL + pgvector"]
        events[("events<br/>append-only")]
        proj[("nodes, edges<br/>projections")]
        emb[("embeddings")]
        prop[("curator queue,<br/>proposals")]
    end

    sidecar["sidecar<br/>BGE-M3 embed + rerank"]
    worker["worker<br/>embeds changed entries"]
    curator["curator-worker<br/>consolidate, link, promote"]
    backup["backup<br/>hourly dump, age-encrypted"]

    agents --> mcp
    people --> web
    gh --> hooks
    mcp & web & hooks --> core
    mcp & web --> search
    core --> events & proj
    search --> proj & emb
    search --> sidecar
    worker --> sidecar
    worker --> emb
    curator --> prop
    backup -.-> db
```

| Container | Code | Role |
|---|---|---|
| `app` | `src/ocellio/api.py`, `mcp/`, `web/`, `hooks/` | One process for the MCP server, the web UI, the REST API and incoming webhooks. Every write goes through the core service layer (`core/`). |
| `postgres` | `migrations/` | PostgreSQL with pgvector: the append-only `events` log, the `nodes` and `edges` projections, embeddings, sign-in state, curator queue and proposals. |
| `worker` | `embed/worker.py` | Embeds new and changed entries through the sidecar and stores the vectors. |
| `curator-worker` | `curator/` | Consolidation, auto-linking and promotion stage proposals. A person approves or rejects them in the web UI; every applied proposal can be reverted. An LLM (relation naming) is opt-in. |
| `sidecar` | `sidecar/` | Embedding (BGE-M3) and cross-encoder rerank (bge-reranker-v2-m3). Optional: without it, search runs on words only (`docker-compose.stub.yml`). |
| `backup` | `backup/` | Dumps the database every hour, encrypted with age, and makes a fresh dump before every migration. |

**Write path:** an agent calls `save_entity` on `/mcp` (or a person acts in the web UI, or a webhook arrives) → the token's scope and the entry's version are checked → one transaction appends the event and updates `nodes`/`edges` → the worker embeds the entry, the curator looks at it later.

**Search path:** `search_entities` or the search box → lexical search (full text plus character search for Chinese and Japanese) and vector search run side by side → reciprocal rank fusion → the sidecar reranks the top hits → only entries the token may see come back.

**Core principle:** every mutation is a command that, in one transaction, appends an immutable event to `events` and applies the derived change to the `nodes`/`edges` projection. Mutation events carry a `pre_image`, so any event is invertible; revert is a forward-appended event (Wikipedia "edit then revert").

## Develop

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -v          # spins a disposable Postgres+pgvector via testcontainers (Docker required)
```

`bash scripts/gen-env.sh` writes a local `.env` including `OCELLIO_WEBHOOK_ENC_KEY`; on a hosted instance the key comes from your hosting platform's environment variables. What the variables mean: **Configuration (operations)** below. Browser tests: `pip install -e ".[e2e]"`, `playwright install chromium`, then `pytest tests/e2e`.

## Configuration (operations)

Settings come from the environment with the `OCELLIO_` prefix (`src/ocellio/settings.py`; templates in `.env.example` and `scripts/gen-env.sh`). Beyond the database / secret-key / admin-token trio, these are easy to miss:

| Variable | Purpose |
|---|---|
| `OCELLIO_RP_ORIGIN` | Public origin, e.g. `https://ocellio.example.org`. Every GitHub-facing URL (app manifest, webhook, callback) is built from it — never from the request host. |
| `OCELLIO_WEBHOOK_ENC_KEY` | Fernet key that encrypts webhook secrets at rest (GitHub App webhook secret, github HMAC secrets). Without it `/integrations/github` shows only a warning and no "create app" button and `POST /hooks/github` answers 401 (fail-closed). Generate: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Losing the key costs one paste (regenerate the secret at GitHub, paste it on the admin page), not a new app. |
| `OCELLIO_GITHUB_APP_MAX_BODY_BYTES` / `OCELLIO_GITHUB_APP_RATE_LIMIT` | App-webhook body cap (default 5 MB) and per-minute limit (default 600; applied per IP and per installation). |
| `OCELLIO_MCP_RATE_LIMIT` / `OCELLIO_MCP_RATE_WINDOW` | Requests per client IP on `/mcp` (default 600 per 60 s). Checked before the 401 challenge and any token lookup; past the limit the answer is `429` with `Retry-After`, and one `rate_limit_hit` per IP and window lands in the auth log. Failed MCP sign-ins are logged there as `mcp_request` with outcome `failure` and a reason. |
| `OCELLIO_IDENTITY_*` | Accept agents from an identity issuer such as koseki: issuer URL, service id and key, local owner and a required rights ceiling. Off when unset; security boundaries in [SECURITY.md](SECURITY.md#identity-issuer). |
| `OCELLIO_SEARCH_RATE_LIMIT` / `OCELLIO_SEARCH_RATE_WINDOW` | Requests per signed-in user on `/api/search`, the ⌘K palette (default 240 per 60 s). |

**Runbook note — GitHub:** exactly **one GitHub App per ocellio instance**; the manifest binds the payload URL `<rp_origin>/hooks/github`, so staging/local instances need their own app. Repo ↔ project connections live on `/integrations/github` (admin) or via the MCP tool `connect_repo` (agents); `/webhooks` only manages generic `whk_` sources.

## Stack

Python 3.12 · FastAPI · asyncpg · Pydantic v2 · PostgreSQL 16 + pgvector · pytest + testcontainers

## License, security, contributing

ocellio is licensed under the [GNU AGPL-3.0](LICENSE). Report vulnerabilities
privately as described in [SECURITY.md](SECURITY.md). Issues are welcome; see
[CONTRIBUTING.md](CONTRIBUTING.md) for how contributions work during the beta.
