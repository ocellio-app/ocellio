"""Rate limit and sign-in audit for the /mcp mount (a48, task 06aca122).

D06 — every failed MCP sign-in leaves one auth_events row: event_type
mcp_request, outcome failure, source mcp, client IP and the reason
(missing_bearer, empty_bearer, invalid_or_expired_token). Successful tool
calls keep their flag-gated mcp_request row (C5).

D07 — McpRateLimit answers 429 once a client IP exceeds
settings.mcp_rate_limit requests per window. It sits in front of the RFC 9728
challenge, so a flood never reaches a token lookup or an audit insert; one
rate_limit_hit is logged per bucket and window. Requests without and with a
bearer count in separate buckets per IP: claude.ai connectors arrive via
Anthropic's shared proxy IPs, and strangers' token-less probes there must not
429 a valid token (pre-merge review a48). A bearer that resolved to a token
within the last hour gets a bucket of its own (task 06aca2a7): strangers'
made-up bearers from the same egress IP fill only the shared bearer bucket
and no longer slow a valid token down. The limiter keeps only the hash.

wrap_mcp_app() is the composition api._lifespan mounts at /mcp; the tests
build the same stack through it.
"""
from __future__ import annotations

import asyncpg
from starlette.requests import Request

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.rate_limit import InProcessRateLimiter, RecentKeys, ReportThrottle
from ocellio.auth.tokens import hash_token
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.mcp.challenge import MCPAuthChallenge
from ocellio.settings import settings

# Blocked hits are not stored: the limiter faces unauthenticated traffic, and
# a flood must not grow the per-IP log past the limit.
_MCP_LIMIT = InProcessRateLimiter(settings.mcp_rate_limit, settings.mcp_rate_window,
                                  count_blocked=False)
_MCP_REPORT = ReportThrottle(settings.mcp_rate_window)
_KNOWN_BEARERS = RecentKeys(3600.0)


def note_valid_bearer(token: str) -> None:
    """Called once a bearer resolved to a token: from now on (for an hour) it
    is limited on its own, not in its IP's shared bearer bucket."""
    _KNOWN_BEARERS.add(hash_token(token))


def _bucket_key(request: Request, ip: str) -> tuple[str, str]:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return f"{rate_key(ip)}|anon", "anon"
    digest = hash_token(auth[7:].strip())
    if digest in _KNOWN_BEARERS:
        return f"token|{digest}", "token"
    return f"{rate_key(ip)}|bearer", "bearer"

_LIMITED_BODY = b'{"error":"rate_limited","error_description":"Too many requests"}'


async def audit_auth_failure(pool: asyncpg.Pool, request: Request, reason: str) -> None:
    """Log one failed MCP sign-in. Best-effort like every auth event: a
    logging failure never changes the answer the client gets."""
    await emit_auth_event(pool, event_type="mcp_request", actor="public",
                          ip=real_client_ip(request),
                          user_agent=request.headers.get("user-agent"),
                          source="mcp", outcome="failure", detail={"reason": reason})


class McpRateLimit:
    """Pure ASGI per-IP limiter for the /mcp mount. Non-HTTP scopes pass
    through untouched — the MCP app's lifespan must still reach it."""

    def __init__(self, app, pool: asyncpg.Pool):
        self.app = app
        self.pool = pool

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        ip = real_client_ip(request)
        key, bucket = _bucket_key(request, ip)
        if not _MCP_LIMIT.hit(key):
            await self.app(scope, receive, send)
            return
        retry_after = str(int(_MCP_LIMIT.window)).encode()
        await send({"type": "http.response.start", "status": 429,
                    "headers": [(b"content-type", b"application/json"),
                                (b"retry-after", retry_after)]})
        await send({"type": "http.response.body", "body": _LIMITED_BODY})
        if _MCP_REPORT.allow(key):
            await emit_auth_event(self.pool, event_type="rate_limit_hit", actor="public",
                                  ip=ip, user_agent=request.headers.get("user-agent"),
                                  source="mcp", outcome="failure",
                                  detail={"endpoint": "mcp", "bucket": bucket})


def wrap_mcp_app(mcp_asgi, pool: asyncpg.Pool):
    """The /mcp stack: per-IP rate limit → RFC 9728 challenge, which logs a
    missing bearer → FastMCP app, whose per-tool auth logs a bad token."""
    async def missing_bearer(scope) -> None:
        await audit_auth_failure(pool, Request(scope), "missing_bearer")

    return McpRateLimit(MCPAuthChallenge(mcp_asgi, on_reject=missing_bearer), pool)
