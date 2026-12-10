"""
ocellio.mcp.tools.registry — list_kinds and list_relations tools (S2-D).

Returns schema_registry rows for scope='kind' and scope='relation'.
Secret kind is never included in output regardless of token permission.
"""
from __future__ import annotations

import asyncpg
from mcp.server.fastmcp import FastMCP, Context

from ocellio.canon.kind_guide import kind_contract, kind_description
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    is_secret,
    make_error_result,
    require_read,
)
from ocellio.mcp.formatting import _coerce
from ocellio.mcp.server import _resolve_auth_from_ctx


def _row_to_registry(row: dict) -> dict:
    return {
        "name": row["name"],
        "observed_count": row.get("observed_count") or 0,
        "status": row.get("status"),
        "description": row.get("description"),
        "first_seen": _coerce(row.get("first_seen")),
        "last_seen": _coerce(row.get("last_seen")),
    }


def _kind_row(row: dict) -> dict:
    """A kind row plus its built-in description and write contract, if any."""
    out = _row_to_registry(row)
    out["description"] = kind_description(row["name"], row.get("description"))
    contract = kind_contract(row["name"])
    if contract is not None:
        out["contract"] = contract
    return out


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    # -----------------------------------------------------------------------
    # list_kinds
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Return registered entity kinds and their prevalence, each with a "
        "description of what it is for and, where one exists, its contract: "
        "the properties and edges the write gate checks (MCP writes get "
        "warnings, not rejections). "
        "The 'secret' kind is never included regardless of token scope. "
        "Optionally filter to kinds observed in a specific context."
    ))
    async def list_kinds(
        ctx: Context,
        context: str | None = None,
        status_filter: str | None = None,
        limit: int = 100,
    ) -> dict:
        """
        List all registered entity kinds.

        Args:
            context:       Optional context to filter kinds observed there.
            status_filter: Optional status: 'emerging', 'established', or 'deprecated'.
            limit:         Max results (default 100, max 500).
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_read(scope)
            if context is not None:
                check_context(scope, context)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 500))

        async with pool.acquire() as conn:
            # Build query with optional context filter.
            conditions = ["r.scope = 'kind'"]
            args: list = []
            i = 1

            if context is not None:
                conditions.append(
                    f"r.name IN (SELECT DISTINCT kind FROM nodes "
                    f"WHERE context = ${i} AND status = 'active')"
                )
                args.append(context)
                i += 1

            if status_filter is not None:
                conditions.append(f"r.status = ${i}")
                args.append(status_filter)
                i += 1

            where = " AND ".join(conditions)
            rows = await conn.fetch(
                f"SELECT r.name, r.observed_count, r.status, r.description, "
                f"r.first_seen, r.last_seen "
                f"FROM schema_registry r WHERE {where} "
                f"ORDER BY r.observed_count DESC LIMIT ${i}",
                *args, limit,
            )

        # Never include the 'secret' kind.
        kinds = [
            _kind_row(dict(r))
            for r in rows
            if not is_secret(r["name"])
        ]

        return {
            "kinds": kinds,
            "returned": len(kinds),
        }

    # -----------------------------------------------------------------------
    # list_relations
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Return registered edge labels (relation types) and their prevalence. "
        "Optionally filter to labels observed in a specific context."
    ))
    async def list_relations(
        ctx: Context,
        context: str | None = None,
        status_filter: str | None = None,
        limit: int = 100,
    ) -> dict:
        """
        List all registered edge relation labels.

        Args:
            context:       Optional context to filter relations observed there.
            status_filter: Optional status filter.
            limit:         Max results (default 100, max 500).
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_read(scope)
            if context is not None:
                check_context(scope, context)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 500))

        async with pool.acquire() as conn:
            conditions = ["r.scope = 'relation'"]
            args: list = []
            i = 1

            if context is not None:
                conditions.append(
                    f"r.name IN (SELECT DISTINCT label FROM edges "
                    f"WHERE context = ${i} AND valid_to IS NULL)"
                )
                args.append(context)
                i += 1

            if status_filter is not None:
                conditions.append(f"r.status = ${i}")
                args.append(status_filter)
                i += 1

            where = " AND ".join(conditions)
            rows = await conn.fetch(
                f"SELECT r.name, r.observed_count, r.status, r.description, "
                f"r.first_seen, r.last_seen "
                f"FROM schema_registry r WHERE {where} "
                f"ORDER BY r.observed_count DESC LIMIT ${i}",
                *args, limit,
            )

        relations = [_row_to_registry(dict(r)) for r in rows]

        return {
            "relations": relations,
            "returned": len(relations),
        }
