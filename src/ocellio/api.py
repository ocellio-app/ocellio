"""
ocellio.api — FastAPI application factory and ASGI entry point (S2-D Task 5).

ASGI object: ``ocellio.api:app`` (the module-level ``app`` instance).

Lifespan (startup):
  1. Build an asyncpg pool from ``settings.database_url``.
  2. Run all pending migrations via
     ``ocellio.db.migration_guard.migrate_guarded`` (backup first, one
     transaction, row-count check — a58),
     then canonicalize stored credential scopes
     (``ocellio.ops.canonicalize_scopes.run(pool, apply=True)``, F040).
  3. If ``settings.admin_token_hash`` is set and no users exist, call
     ``ensure_admin(pool, settings.admin_token_hash)`` to bootstrap an admin;
     then ``sync_admin_login_token`` re-keys the admin's sign-in token when the
     env admin token was rotated (a50).
  4. Construct one warm ``Embedder`` via ``make_embedder(settings)`` and store
     it on ``app.state.embedder``.  The pool is stored on ``app.state.pool``.
  5. Build the MCP ASGI app via ``create_mcp_server`` + ``streamable_http_app()``,
     wrap it with ``mcp.guard.wrap_mcp_app`` (per-IP rate limit, RFC 9728
     challenge, failed-sign-in audit), mount it at ``/mcp``, and enter the
     ``StreamableHTTPSessionManager.run()`` context so the session manager's
     task group is alive for all requests.

Lifespan (shutdown):
  - Exit the MCP session manager context (graceful shutdown).
  - Close the asyncpg pool.
  - Call ``aclose()`` on the embedder if it exposes that method (HttpEmbedder).

Routes:
  - GET  /health   readiness: pool SELECT 1   → 200 db=ok / 503 db=down
  - GET  /internal/embedding-status/{node_id} → embedding row presence check
                                               (requires admin bearer token)
  - Includes auth_router   (prefix /auth)
  - Includes oauth_router  (no prefix — owns /.well-known/* and /oauth/*)
  - Includes webauthn_router (prefix /auth — passkey routes)
  - Mount /mcp → guarded FastMCP streamable-HTTP ASGI app (lifespan-managed)

``create_app()`` is the factory used in tests so they can inject pool/embedder
via ``app.state`` instead of triggering the real lifespan.  The MCP server is
NOT mounted by ``create_app()``; tests that need MCP mount it manually and
run the MCP Starlette app's lifespan with ``run_lifespan(mcp_starlette_app)``.

The module-level ``app`` is produced by ``create_app(lifespan=_lifespan)``
and is the single ASGI entry point for production.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from ocellio.auth import (
    auth_router,
    ensure_admin,
    oauth_router,
    sync_admin_login_token,
    webauthn_router,
)
from ocellio.auth.effective import EffectiveDenied
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.issuer_setup import start_issuer, stop_issuer
from ocellio.auth.setup_code import SETUP_TTL_HOURS, ensure_setup_code
from ocellio.db.migration_guard import migrate_guarded
from ocellio.db.pool import make_pool
from ocellio.embed.client import make_embedder
from ocellio.mcp.guard import wrap_mcp_app
from ocellio.mcp.server import create_mcp_server
from ocellio.ops import canonicalize_scopes
from ocellio.settings import settings
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def create_app(lifespan=None) -> FastAPI:
    """
    Build and return the FastAPI application.

    Routes and mounts are wired here.  Pass ``lifespan`` to attach a lifespan
    context (used by the production ``app`` singleton).

    In tests, callers inject ``app.state.pool`` and ``app.state.embedder``
    directly and skip the lifespan.  MCP is not mounted by this factory;
    tests that need MCP mount it manually::

        fastapi_app = create_app()
        fastapi_app.state.pool = pool
        fastapi_app.state.embedder = embedder
        fastapi_app.mount("/mcp", mcp_starlette_app)
        async with run_lifespan(mcp_starlette_app):
            ...
    """
    fastapi_app = FastAPI(title="ocellio", version="2.0.0", lifespan=lifespan)

    # ------------------------------------------------------------------
    # /mcp and /mcp/ reach the same endpoint, no 307 (a66, mcp.slash).
    # Added first, so it runs innermost, right before routing.
    # ------------------------------------------------------------------
    from ocellio.mcp.slash import McpSlashMiddleware
    fastapi_app.add_middleware(McpSlashMiddleware)

    # ------------------------------------------------------------------
    # CORS for browser MCP clients (wave 1 #8) — pure ASGI, /mcp-scoped,
    # SSE-safe. Without it, claude.ai fails the preflight.
    # ------------------------------------------------------------------
    from ocellio.web.cors import McpCorsMiddleware
    fastapi_app.add_middleware(McpCorsMiddleware)
    # Outermost: HSTS + nosniff on every response, CORS preflights included (a52).
    from ocellio.web.security import TransportSecurityMiddleware
    fastapi_app.add_middleware(TransportSecurityMiddleware)

    # ------------------------------------------------------------------
    # Auth routers
    # ------------------------------------------------------------------
    fastapi_app.include_router(auth_router)
    fastapi_app.include_router(oauth_router)
    fastapi_app.include_router(webauthn_router)

    # ------------------------------------------------------------------
    # S4 human web shell: web_router (login/dashboard/entities/graph/shares/
    # bootstrap/logout/api) + /static, mounted after auth, before /mcp.
    # ------------------------------------------------------------------
    from ocellio.web.mount import mount_web
    mount_web(fastapi_app)

    # ------------------------------------------------------------------
    # Inbound webhook ingestion (/hooks/github, /hooks/generic)
    # ------------------------------------------------------------------
    from ocellio.hooks import router as hooks_router
    fastapi_app.include_router(hooks_router)

    # ------------------------------------------------------------------
    # GET /health
    # ------------------------------------------------------------------

    @fastapi_app.get("/health", tags=["ops"])
    async def health(request: Request) -> JSONResponse:
        """Readiness probe: fast, bounded DB check + release identity.

        Acquires a pool connection and runs ``SELECT 1`` — the query is bounded
        by the pool's ``command_timeout`` and the acquire itself is bounded so
        an exhausted pool is detected too.  Returns HTTP 503 with
        ``{"status": "degraded", "db": "down", ...}`` when the DB/pool is
        unreachable, so an orchestrator restarts a DB-dead / pool-exhausted
        container instead of keeping it 'healthy'; otherwise HTTP 200 with
        ``{"status": "ok", "db": "ok", ...}``.  Release identity (version /
        commit / release tag) is surfaced in both branches.  ``/ping`` remains
        the pure, tokenless liveness probe.
        """
        from ocellio.version import release_info
        info = release_info()
        try:
            pool: asyncpg.Pool = request.app.state.pool
            async with pool.acquire(timeout=settings.pool_command_timeout) as conn:
                await conn.execute("SELECT 1")
        except Exception:
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "db": "down", **info},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "db": "ok", **info},
        )

    # ------------------------------------------------------------------
    # GET /ping — v1 parity (wave 1 #8): unauthenticated plain-text pong
    # for uptime monitors (index.ts:122).
    # ------------------------------------------------------------------

    @fastapi_app.get("/ping", tags=["ops"], response_class=PlainTextResponse)
    async def ping_route() -> str:
        """Tokenless uptime probe — returns literal 'pong'."""
        return "pong"

    # ------------------------------------------------------------------
    # GET /internal/embedding-status/{node_id}
    # ------------------------------------------------------------------

    @fastapi_app.get("/internal/embedding-status/{node_id}", tags=["ops"])
    async def embedding_status(node_id: str, request: Request) -> JSONResponse:
        """
        Return whether a node has a current embedding row.

        Requires a valid admin ``Authorization: Bearer <token>`` header.
        Returns 401 if no token is provided, 403 if the token lacks admin
        permission.

        Response shape::

            {
              "node_id":      "<uuid>",
              "has_embedding": true | false,
              "content_hash": "<sha256-hex>" | null
            }

        Returns 404 if the node does not exist in the ``nodes`` table.
        The node need not be ``status='active'`` — archived nodes can still
        have stale embedding rows.
        """
        # --- Auth gate: require admin bearer token ---
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.lower().startswith("bearer "):
            return JSONResponse(
                status_code=401,
                content={"detail": "missing_or_invalid_credentials"},
            )
        token = auth_header[7:].strip()
        if not token:
            return JSONResponse(
                status_code=401,
                content={"detail": "missing_or_invalid_credentials"},
            )

        pool: asyncpg.Pool = fastapi_app.state.pool
        try:
            async with pool.acquire() as conn:
                auth = await resolve_scope_from_token(conn, token)
        except EffectiveDenied as exc:
            return JSONResponse(status_code=exc.status, content={"detail": exc.code})

        if auth is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "invalid_or_expired_token"},
            )
        if auth.scope.permission != "admin":
            return JSONResponse(
                status_code=403,
                content={"detail": "admin permission required"},
            )

        # --- Validate UUID format ---
        try:
            uuid.UUID(node_id)
        except ValueError:
            return JSONResponse(
                status_code=422,
                content={"detail": f"invalid UUID: {node_id!r}"},
            )

        async with pool.acquire() as conn:
            # Check the node exists at all
            node_row = await conn.fetchrow(
                "SELECT id FROM nodes WHERE id = $1",
                uuid.UUID(node_id),
            )
            if node_row is None:
                return JSONResponse(
                    status_code=404,
                    content={"detail": f"node {node_id!r} not found"},
                )

            # Check the embeddings table
            embed_row = await conn.fetchrow(
                "SELECT content_hash FROM embeddings WHERE node_id = $1",
                uuid.UUID(node_id),
            )

        has_embedding = embed_row is not None
        content_hash = embed_row["content_hash"] if has_embedding else None

        return JSONResponse(
            status_code=200,
            content={
                "node_id": node_id,
                "has_embedding": has_embedding,
                "content_hash": content_hash,
            },
        )

    return fastapi_app


# ---------------------------------------------------------------------------
# Production lifespan — pool + migrate + admin bootstrap + embedder + MCP
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(fastapi_app: FastAPI):
    """
    FastAPI lifespan: runs on startup, then yields, then runs on shutdown.

    Only used when running the production ``app`` object (``ocellio.api:app``).
    Tests bypass this by injecting state directly.

    MCP session manager is entered here so the StreamableHTTPSessionManager
    task group is live for all /mcp requests.  Without this, every real /mcp
    call raises RuntimeError "Task group is not initialized".
    """
    # 1. Build pool
    pool = await make_pool(settings.database_url)
    fastapi_app.state.pool = pool

    # 2. Run migrations behind the guard (a58): a fresh backup from the backup
    #    sidecar first, then all pending files in one transaction with a
    #    row-count check. MigrationBlocked propagates on purpose — the app does
    #    not start and the database is unchanged.
    await migrate_guarded(pool, backup_required=settings.migration_backup_required,
                          backup_timeout_s=settings.migration_backup_timeout_s)

    # 2b. Canonicalize stored credential scopes (F040, ADR 2026-07-02). Runs on
    #     every start and is idempotent: a start without drift writes nothing.
    #     What a start run writes and what it only reports for human review is
    #     decided in ops/canonicalize_scopes.py. Errors propagate on purpose —
    #     a start with half-checked credential scopes must fail loudly, not serve.
    await canonicalize_scopes.run(pool, apply=True)

    # 3. Admin bootstrap. A rotated OCELLIO_ADMIN_TOKEN re-keys the admin's
    #    sign-in token right here (a50): old value dead everywhere, new one signs in.
    if settings.admin_token_hash:
        await ensure_admin(pool, settings.admin_token_hash)
        await sync_admin_login_token(pool, settings.admin_token_hash)
    else:
        # Self-hosting without an env token (task 06b09312-1057): a one-time
        # setup code in the log, re-keyed on every start while setup is open.
        code = await ensure_setup_code(pool)
        if code:
            print(f"\n  ocellio setup code: {code}\n"
                  f"  Open {settings.rp_origin}/bootstrap and paste it. It works once,"
                  f" for {SETUP_TTL_HOURS} hours, until the first passkey is registered.\n",
                  flush=True)

    # 3b. Identity issuer (koseki S1-07): off without OCELLIO_IDENTITY_ISSUER_URL;
    #     a bad configuration logs an error and stays off; discovery never blocks.
    issuer_started = await start_issuer(pool, settings)

    # 4. Warm embedder
    embedder = make_embedder(settings)
    fastapi_app.state.embedder = embedder

    # 5. Build MCP ASGI app and mount BEFORE entering the session manager
    #    so routing is wired up before any requests can arrive.
    # DNS-rebinding/Host validation off: this is a public HTTPS resource behind a
    # trusted proxy with Bearer-token auth, so the SDK's localhost-oriented Host
    # check (which 421s a real public host name) is both wrong and moot here.
    mcp_server = create_mcp_server(
        pool, embedder,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    mcp_asgi = mcp_server.streamable_http_app()  # creates session_manager lazily
    # Wrap with the per-IP rate limit and the RFC 9728 401 challenge, so OAuth
    # clients can discover the auth server (claude.ai et al. need
    # WWW-Authenticate on an unauthenticated probe) and failed sign-ins are
    # logged (a48, mcp.guard).
    fastapi_app.mount("/mcp", wrap_mcp_app(mcp_asgi, pool))
    fastapi_app.state.mcp_server = mcp_server

    # 6. Enter the MCP session manager lifespan — starts the task group that
    #    handles StreamableHTTP sessions.  Must stay alive for the full
    #    request-serving lifetime of the app.
    async with mcp_server.session_manager.run():
        try:
            yield
        finally:
            # Shutdown: stop the issuer, close pool, close embedder if it supports it
            await stop_issuer(issuer_started)
            await pool.close()
            if hasattr(embedder, "aclose"):
                await embedder.aclose()


# ---------------------------------------------------------------------------
# Module-level app — ASGI entry point: ocellio.api:app
# Single source of truth: all routes come from create_app(), lifespan attached.
# ---------------------------------------------------------------------------

app = create_app(lifespan=_lifespan)
