"""
ocellio.mcp.server — MCP server factory (S2-D, Task 1: SDK pin).

Real MCP SDK API (mcp==1.27.x, verified by inspection):
================================================================

SDK class: ``mcp.server.fastmcp.FastMCP``
    High-level MCP server.  Construction::

        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("server-name", stateless_http=True)

    ``stateless_http=True``: each POST creates a fresh transport — no
    session tracking.  Required for mounting under FastAPI where we handle
    our own auth per request rather than at session-init time.

Tool registration via decorator::

    @mcp.tool()
    async def my_tool(arg: str, ctx: Context) -> dict:
        ...

    Parameters typed with Pydantic-supported annotations become the tool's
    JSON Schema.  The special ``ctx: Context`` parameter is injected by the
    SDK and is NOT part of the tool's input schema.

Per-request HTTP headers inside a tool::

    from mcp.server.fastmcp import Context
    from starlette.requests import Request

    async def my_tool(ctx: Context) -> str:
        req: Request = ctx.request_context.request   # Starlette Request
        auth_header = req.headers.get("authorization", "")

    Flow:
      HTTP POST → StreamableHTTPServerTransport._handle_post_request
               → ServerMessageMetadata(request_context=starlette_request)
               → SessionMessage.message_metadata
               → Server._handle_request sets RequestContext.request = starlette_request
               → ctx.request_context.request  ← this is the Starlette Request

ASGI mounting under FastAPI::

    from fastapi import FastAPI
    asgi_app = mcp.streamable_http_app()   # returns a Starlette app
    app.mount("/mcp", asgi_app)

    ``streamable_http_app()`` returns a ``starlette.applications.Starlette``
    instance that implements the ASGI3 interface.  It manages its own lifespan
    (starts/stops the StreamableHTTPSessionManager).

Auth strategy (S2-D design):
    We do NOT use the SDK's built-in OAuth/token-verifier machinery (it
    requires an external OIDC server).  Instead, every tool handler reads
    the raw ``Authorization: Bearer <token>`` header from the Starlette
    Request and calls ``resolve_bearer`` (S2-C; koseki S1-07).  If the
    token is absent or invalid, the tool raises ``McpAuthError`` which is
    mapped to a JSON-RPC error response by the SDK.

    This approach keeps auth self-contained in ocellio's own token store
    and avoids dragging in any external OIDC infrastructure.

Error handling:
    Raise ``McpAuthError`` for 401-equivalent errors.
    Raise ``McpPermissionError`` for 403-equivalent errors.
    The SDK catches these as ``mcp.McpError`` and returns a JSON-RPC error.

================================================================
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from typing import Any

import asyncpg
from mcp.server.fastmcp import FastMCP, Context
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request

from ocellio.auth.effective import EffectiveDenied
from ocellio.auth.resolve import resolve_bearer
from ocellio.client_ip import real_client_ip
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import McpAuthError, McpPermissionError  # single source of truth
from ocellio.mcp.guard import audit_auth_failure, note_valid_bearer
from ocellio.mcp.instructions import INSTRUCTIONS


# a51 (audit): the tool call in flight — name plus the id it targets — so the
# mcp_request row can say WHAT was called. Set by _AuditedFastMCP.call_tool,
# read by _resolve_auth_from_ctx in the same task. Argument values other than
# ids are never logged.
_TOOL_CALL: ContextVar[tuple[str, str | None] | None] = ContextVar("ocellio_tool_call",
                                                                    default=None)
_ID_KEYS = ("id", "node_id", "edge_id", "src_id", "proposal_id", "project_id")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _target_id(arguments: dict[str, Any] | None) -> str | None:
    """The first uuid-shaped id argument of a tool call, or None."""
    for key in _ID_KEYS:
        value = (arguments or {}).get(key)
        if isinstance(value, str) and _UUID_RE.fullmatch(value.strip()):
            return value.strip().lower()
    return None


class _AuditedFastMCP(FastMCP):
    """FastMCP that records the tool call in flight for the audit row. The
    low-level handler binds self.call_tool in FastMCP.__init__, so overriding
    it here covers every tool without touching the tools themselves."""

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        marker = _TOOL_CALL.set((name, _target_id(arguments)))
        try:
            return await super().call_tool(name, arguments)
        finally:
            _TOOL_CALL.reset(marker)


async def _resolve_auth_from_ctx(ctx: Context, pool: asyncpg.Pool):
    """
    Extract and resolve the bearer token from the inbound Starlette Request.

    Returns an ``AuthContext`` (S2-C).  Raises ``McpAuthError`` if the
    Authorization header is absent or the token cannot be resolved.
    """
    req: Request = ctx.request_context.request  # type: ignore[assignment]
    auth_header = req.headers.get("authorization", "")
    # a48 (D06): each rejection is logged before it is raised — a failed
    # sign-in used to leave no trace at all. Behind the /mcp mount a missing
    # bearer never gets here (mcp.guard: the 401 challenge logs it).
    if not auth_header.lower().startswith("bearer "):
        await audit_auth_failure(pool, req, "missing_bearer")
        raise McpAuthError("missing bearer token")
    token = auth_header[7:].strip()
    if not token:
        await audit_auth_failure(pool, req, "empty_bearer")
        raise McpAuthError("empty bearer token")

    from ocellio.settings import settings as _settings
    try:
        # koseki S1-07: an issuer credential is checked before a connection is
        # taken; a cached acceptance is logged by the mcp_request row below.
        auth = await resolve_bearer(pool, token, log_cached=not _settings.audit_mcp_requests)
    except EffectiveDenied as exc:
        # AO2: owner_inactive / principal_inactive / scope_empty — logged by name.
        # koseki S1-07: an issuer refusal carries the message the agent reads and
        # its own code (issuer_unavailable for the 503 cases, name_conflict).
        await audit_auth_failure(pool, req, exc.code)
        raise McpAuthError(getattr(exc, "message", exc.code),
                           domain_code=getattr(exc, "domain_code", "auth_invalid")) from exc

    if auth is None:
        await audit_auth_failure(pool, req, "invalid_or_expired_token")
        raise McpAuthError("invalid or expired token")
    note_valid_bearer(token)   # task 06aca2a7: own rate-limit bucket from now on

    # C5: one mcp_request auth-event per resolved tool call (best-effort, flag-gated).
    from ocellio.settings import settings as _settings
    if _settings.audit_mcp_requests:
        from ocellio.auth.auth_events import emit as _emit_auth_event
        tool, target = _TOOL_CALL.get() or (None, None)
        await _emit_auth_event(
            pool, event_type="mcp_request",
            user_id=getattr(auth, "user_id", None),
            actor=getattr(auth, "actor_id", None), source="mcp",
            ip=real_client_ip(req), user_agent=req.headers.get("user-agent"),
            detail={"token_kind": getattr(auth, "token_kind", None),
                    "token_id": getattr(auth, "token_id", None),
                    "client_id": getattr(auth, "client_id", None),
                    "setup_id": getattr(auth, "setup_id", None),
                    "tool": tool, "target_id": target})
    return auth


def create_mcp_server(
    pool: asyncpg.Pool,
    embedder: Embedder,
    *,
    transport_security: TransportSecuritySettings | None = None,
) -> FastMCP:
    """
    Build and return a ``FastMCP`` instance with all ocellio tools registered.

    Parameters
    ----------
    pool:
        An open asyncpg connection pool.
    embedder:
        An ``Embedder`` implementation (StubEmbedder in tests, HttpEmbedder in
        production).
    transport_security:
        Optional ``TransportSecuritySettings``.  Defaults to ``None`` (no DNS
        rebinding protection) so the server can be mounted at any path under
        FastAPI without host-header restrictions.  Pass a configured instance
        to harden production deployments.

    Returns a ``FastMCP`` whose ASGI app is obtained via
    ``server.streamable_http_app()`` and can be mounted under FastAPI::

        app.mount("/mcp", server.streamable_http_app())

    The server is configured ``stateless_http=True`` so each HTTP POST is
    independently authenticated — there is no shared session state between
    requests.

    The ``streamable_http_path`` is set to ``"/"`` so that when the app is
    mounted at ``/mcp`` in FastAPI the tool endpoint becomes ``/mcp`` (not
    ``/mcp/mcp``).
    """
    mcp = _AuditedFastMCP(
        "ocellio",
        instructions=INSTRUCTIONS,
        stateless_http=True,
        streamable_http_path="/",
        transport_security=transport_security,
    )

    # -----------------------------------------------------------------
    # Tool: ping — trivial liveness probe (requires valid bearer token)
    # -----------------------------------------------------------------

    @mcp.tool(description="Liveness probe. Returns 'pong' plus the actor_id of the resolved token.")
    async def ping(ctx: Context) -> dict:  # type: ignore[return]
        """
        Trivial authenticated liveness probe.

        Requires a valid ``Authorization: Bearer <pt_…>`` header.
        Returns ``{"status": "ok", "actor_id": "<actor>"}`` on success.
        """
        auth = await _resolve_auth_from_ctx(ctx, pool)
        return {"status": "ok", "actor_id": auth.actor_id}

    # -----------------------------------------------------------------
    # S2-D Task 2: register all domain tools
    # -----------------------------------------------------------------
    from ocellio.mcp.tools import (
        context_load, search, nodes, traverse, edges, registry, proposals,
        listing, lint, skills, audit, github,
    )

    context_load.register(mcp, pool, embedder)
    search.register(mcp, pool, embedder)
    nodes.register(mcp, pool, embedder)
    traverse.register(mcp, pool, embedder)
    edges.register(mcp, pool, embedder)
    registry.register(mcp, pool, embedder)
    proposals.register(mcp, pool, embedder)
    listing.register(mcp, pool, embedder)
    lint.register(mcp, pool, embedder)
    skills.register(mcp, pool, embedder)
    audit.register(mcp, pool, embedder)
    github.register(mcp, pool, embedder)   # GitHub App: connect_repo (Spec §6.4)

    return mcp
