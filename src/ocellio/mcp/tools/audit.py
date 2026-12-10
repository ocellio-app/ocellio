"""ocellio.mcp.tools.audit (C5) — admin read of the auth/security event log.

Surfaces the auth_events table (login, oauth, token, session, passkey, rate-limit,
mcp_request). Admin scope only — these are security records. Read-only.
"""
from __future__ import annotations

import json

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    make_error_result,
    require_admin,
)
from ocellio.mcp.formatting import _coerce
from ocellio.mcp.server import _resolve_auth_from_ctx


def _row(r: dict) -> dict:
    d = r["detail"]
    return {
        "id": str(r["id"]), "event_type": r["event_type"],
        "user_id": str(r["user_id"]) if r["user_id"] else None,
        "actor": r["actor"], "context": r["context"],
        "ip": str(r["ip"]) if r["ip"] else None, "source": r["source"],
        "outcome": r["outcome"],
        "detail": json.loads(d) if isinstance(d, str) else (d or {}),
        "created_at": _coerce(r["created_at"]),
    }


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "Read the auth/security event log (login, oauth, token, session, passkey, "
        "rate_limit_hit, mcp_request). Admin scope. Filters: event_type, outcome "
        "('success'|'failure'), user_id. Paginated (limit 1..500, offset). Newest first."
    ))
    async def auth_events(ctx: Context, event_type: str | None = None,
                          outcome: str | None = None, user_id: str | None = None,
                          limit: int = 50, offset: int = 0) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        try:
            require_admin(auth.scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        conds, params = [], []
        for col, val in (("event_type", event_type), ("outcome", outcome)):
            if val is not None:
                params.append(val)
                conds.append(f"{col} = ${len(params)}")
        if user_id is not None:
            params.append(str(user_id))
            conds.append(f"user_id = ${len(params)}::uuid")
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        async with pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT count(*) FROM auth_events {where}", *params)
            rows = await conn.fetch(
                "SELECT id, event_type, user_id, actor, context, ip, source, outcome, "
                f"detail, created_at FROM auth_events {where} "
                f"ORDER BY seq DESC LIMIT ${len(params)+1} OFFSET ${len(params)+2}",
                *params, limit, offset)
        return {"events": [_row(dict(r)) for r in rows], "count": total,
                "returned": len(rows), "limit": limit, "offset": offset}
