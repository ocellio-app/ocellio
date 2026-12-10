"""
ocellio.mcp.tools.traverse — get_related tool (S2-D).

One-hop graph traversal from a node. Returns its active edges and peer nodes.
Enforces read scope, context scoping, and secret filtering on peers.
"""
from __future__ import annotations

from typing import Literal

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    is_secret,
    kind_in_scope,
    make_error_result,
    peer_join,
    peer_visible_sql,
    require_read,
)
from ocellio.mcp.formatting import _coerce, node_to_preview, props_to_obj
from ocellio.mcp.server import _resolve_auth_from_ctx
from ocellio.temporal import edges_active_clause, parse_as_of


async def _fetch_node(conn: asyncpg.Connection, node_id: str) -> dict | None:
    row = await conn.fetchrow(
        "SELECT id, kind, title, body, properties, context, status, version, updated_at "
        "FROM nodes WHERE id = $1",
        node_id,
    )
    return dict(row) if row else None


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:
    @mcp.tool(description=(
        "Traverse one hop of the graph from a node. "
        "Returns active edges and their peer nodes (body_preview). "
        "Secret peers are silently excluded for non-admin tokens. "
        "Pass as_of (ISO timestamp) for point-in-time traversal: edges valid "
        "at that moment, including since-invalidated ones."
    ))
    async def get_related(
        id: str,
        ctx: Context,
        direction: str = "both",
        labels: list[str] | None = None,
        limit: int = 20,
        as_of: str | None = None,
    ) -> dict:
        """
        Traverse graph edges from/to a node.

        Args:
            id:        Source node UUID (required).
            direction: 'out', 'in', or 'both' (default 'both').
            labels:    Optional list of edge labels to filter.
            limit:     Max edges to return (default 20, max 100).
            as_of:     Optional ISO timestamp — traverse the graph as it was
                       at that moment. Invalid values fall back to now.
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_read(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 100))
        if direction not in ("out", "in", "both"):
            direction = "both"

        # Strict as_of: a malformed timestamp is an agent error, not a silent
        # fall-through to "now" (the web UI is lenient; the tool is explicit).
        as_of_dt = parse_as_of(as_of)
        if as_of and as_of_dt is None:
            return make_error_result(
                "invalid_argument",
                f'as_of must be an ISO 8601 date or datetime, got "{as_of}"')

        async with pool.acquire() as conn:
            source_node = await _fetch_node(conn, id)
            if source_node is None:
                return make_error_result("not_found", f"node {id} not found")

            # Secret source: admin-only.
            if is_secret(source_node.get("kind")) and scope.permission != "admin":
                return make_error_result("not_found", f"node {id} not found")

            # FIX D: cross-context existence leak — collapse to not_found (not permission_denied).
            try:
                check_context(scope, source_node["context"])
            except McpPermissionError:
                return make_error_result("not_found", f"node {id} not found")

            # FIX C: scope.kinds — source node kind outside token's allowed kinds → not_found.
            if not kind_in_scope(scope, source_node.get("kind")):
                return make_error_result("not_found", f"node {id} not found")

            # Build WHERE clause for direction. $2 is always the as_of
            # timestamp (NULL → currently-active edges) — the same shared
            # temporal clause as the web surfaces (wave 1 #4).
            conditions = [edges_active_clause("$2")]
            args: list = [id, as_of_dt]
            i = 3

            if direction == "out":
                conditions.append("e.src_id = $1::uuid")
            elif direction == "in":
                conditions.append("e.dst_id = $1::uuid")
            else:  # both
                conditions.append("(e.src_id = $1::uuid OR e.dst_id = $1::uuid)")

            if labels:
                conditions.append(f"e.label = ANY(${i})")
                args.append(labels)
                i += 1

            # Task 06abbcea: drop edges to hidden peers BEFORE the LIMIT —
            # filtering after it returned a shortened list that told the
            # caller how many hidden neighbours sit in the first page.
            conditions.append(peer_visible_sql(scope, "p", args))
            where = " AND ".join(conditions)
            edge_rows = await conn.fetch(
                f"SELECT e.id, e.src_id, e.dst_id, e.label, e.properties, "
                f"e.context, e.version, e.valid_from, e.confidence "
                f"FROM edges e {peer_join('$1::uuid')} WHERE {where} LIMIT ${len(args) + 1}",
                *args, limit,
            )

            edges = []
            for edge in edge_rows:
                edge_dict = dict(edge)
                # Determine direction relative to source.
                src_str = _coerce(edge_dict["src_id"])
                dst_str = _coerce(edge_dict["dst_id"])
                if src_str == id:
                    rel_direction = "out"
                    peer_id = dst_str
                else:
                    rel_direction = "in"
                    peer_id = src_str

                peer = await _fetch_node(conn, peer_id)
                if peer is None:
                    continue

                # Drop secret peers for non-admin.
                if is_secret(peer.get("kind")) and scope.permission != "admin":
                    continue

                # Drop peers outside token's context scope.
                try:
                    check_context(scope, peer["context"])
                except McpPermissionError:
                    continue

                # FIX C: drop peers whose kind is outside token's allowed kinds.
                if not kind_in_scope(scope, peer.get("kind")):
                    continue

                conf = edge_dict.get("confidence")
                edges.append({
                    "edge_id": _coerce(edge_dict["id"]),
                    "label": edge_dict["label"],
                    "direction": rel_direction,
                    "properties": props_to_obj(edge_dict.get("properties")),
                    # v1 read-side default: unstated confidence reads as 1.0.
                    "confidence": conf if conf is not None else 1.0,
                    "peer": node_to_preview(peer),
                })

        return {
            "source_id": id,
            "edges": edges,
            "returned": len(edges),
        }
