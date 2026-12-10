"""ocellio.mcp.tools.listing (parity C2) — list_entities.

Paginated enumeration of nodes by kind / context / status / properties / relation,
with scope + secret enforcement. Mirrors v1 list_entities (minus the eval-snapshot
filter, which v2 has no concept of). Read scope; results are limited to the token's
allowed contexts/kinds and never include secret nodes.
"""
from __future__ import annotations

import re

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.auth.scope import not_secret_sql
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    check_kind,
    is_secret,
    make_error_result,
    peer_join,
    peer_visible_sql,
    require_read,
)
from ocellio.canon.relations import canonical_filter
from ocellio.mcp.formatting import node_to_preview
from ocellio.mcp.server import _resolve_auth_from_ctx

# secret kinds never appear in a listing (SQL approximation of canonical_key).
_NOT_SECRET = not_secret_sql("n")
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "List entities (nodes) with optional filters: kind, context, status "
        "(default excludes archived), properties (exact-match map), has_relation "
        "({relation, target_id?, direction?'out'|'in'|'any'}). Paginated (limit 1..500, "
        "offset). property_keys picks which properties come back ([] = none). "
        "Read scope; results limited to the token's contexts/kinds; secrets excluded."
    ))
    async def list_entities(
        ctx: Context,
        kind: str | None = None,
        context: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        properties: dict | None = None,
        has_relation: dict | None = None,
        property_keys: list[str] | None = None,
    ) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        scope = auth.scope
        try:
            require_read(scope)
            if context is not None:
                check_context(scope, context)
            if kind is not None:
                check_kind(scope, kind)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        conds: list[str] = [_NOT_SECRET]
        params: list = []

        def add(tmpl: str, value) -> None:
            params.append(value)
            conds.append(tmpl.format(n=len(params)))

        if status is not None:
            add("n.status = ${n}", status)
        else:
            conds.append("n.status <> 'archived'")
        if kind is not None:
            add("n.kind = ${n}", kind)
        elif scope.kinds:
            add("n.kind = ANY(${n}::text[])", scope.kinds)
        if context is not None:
            add("n.context = ${n}", context)
        elif scope.contexts:
            add("n.context = ANY(${n}::text[])", scope.contexts)
        if properties:
            for key, val in properties.items():
                if _KEY_RE.match(str(key)):  # validated key is safe to interpolate
                    params.append(str(val))
                    conds.append(f"n.properties->>'{key}' = ${len(params)}")
        if isinstance(has_relation, dict) and has_relation.get("relation"):
            # FR-5: an old relation name filters on its canonical one.
            relation, direction = canonical_filter(has_relation["relation"],
                                                   has_relation.get("direction", "any"))
            params.append(relation)
            ec = ["e.valid_to IS NULL", f"e.label = ${len(params)}"]
            ec.append({"out": "e.src_id = n.id", "in": "e.dst_id = n.id"}.get(
                direction, "(e.src_id = n.id OR e.dst_id = n.id)"))
            if has_relation.get("target_id"):
                params.append(str(has_relation["target_id"]))
                ti = len(params)
                ec.append({"out": f"e.dst_id = ${ti}::uuid", "in": f"e.src_id = ${ti}::uuid"}.get(
                    direction, f"(e.dst_id = ${ti}::uuid OR e.src_id = ${ti}::uuid)"))
            # Task 06abbcea: only edges to a node the token can see count —
            # otherwise the filter confirms an edge to a hidden id.
            ec.append(peer_visible_sql(scope, "p", params))
            conds.append(f"EXISTS (SELECT 1 FROM edges e {peer_join('n.id')} "
                         f"WHERE {' AND '.join(ec)})")

        where = " AND ".join(conds)
        where_params = list(params)
        async with pool.acquire() as conn:
            total = await conn.fetchval(
                f"SELECT count(*) FROM nodes n WHERE {where}", *where_params)
            rows = await conn.fetch(
                f"SELECT n.id, n.kind, n.title, n.body, n.properties, n.context, n.status, "
                f"n.version, n.created_at, n.updated_at, n.created_by, n.updated_by "
                f"FROM nodes n WHERE {where} ORDER BY n.updated_at DESC "
                f"LIMIT ${len(where_params)+1} OFFSET ${len(where_params)+2}",
                *where_params, limit, offset)
        # Belt-and-suspenders: the SQL _NOT_SECRET predicate doesn't unaccent, so a
        # canonical is_secret() pass catches accented secret-kind variants too.
        entities = [node_to_preview(dict(r), property_keys=property_keys)
                    for r in rows if not is_secret(r["kind"])]
        return {"entities": entities, "count": total, "returned": len(entities),
                "limit": limit, "offset": offset}
