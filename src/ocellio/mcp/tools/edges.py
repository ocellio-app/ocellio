"""
ocellio.mcp.tools.edges — link_entities and unlink_entity tools (S2-D).

link_entities: create a directed, labelled edge between two nodes.
unlink_entity: invalidate an edge (set valid_to = now()).

Scope enforcement:
- link_entities: require_write + check_context on the RESOLVED edge context
                 (ADR 2026-07-02); an endpoint that is missing, secret (for a
                 non-admin), outside the context or kind scope, or not active
                 → one not_found; an idempotent replay of an edge whose
                 endpoints the token cannot see → the invalid_operation of a
                 key spent on a different operation.
- unlink_entity: require_write + check_context on edge; an endpoint outside
                 the context or kind scope → not_found like a missing edge
                 (task 16950805); secret endpoints → require_admin.

Write results carry canonicalisation hints forwarded from S1-B.
Note: unlink_entity takes ONLY edge_id (no expected_version — matches core invalidate_edge).
"""
from __future__ import annotations

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.domain.errors import IdempotencyKeyReused, InvalidOperation, NotFound
from ocellio.domain.events import CreateEdge
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    is_secret,
    kind_in_scope,
    make_error_result,
    node_visible,
    require_write,
    scoped_idempotency_key,
)
from ocellio.mcp.formatting import _coerce, props_to_obj
from ocellio.mcp.server import _resolve_auth_from_ctx


async def _fetch_node(conn: asyncpg.Connection, node_id: str) -> dict | None:
    """Return {kind, context, status} for a node, or None if it does not exist.
    context/status are needed to enforce endpoint scope and the active-node
    contract on link_entities (prod-audit B2)."""
    row = await conn.fetchrow(
        "SELECT kind, context, status FROM nodes WHERE id = $1", node_id)
    return dict(row) if row else None


async def _fetch_edge(conn: asyncpg.Connection, edge_id: str) -> dict | None:
    row = await conn.fetchrow(
        "SELECT id, src_id, dst_id, label, properties, context, version, "
        "valid_from, valid_to "
        "FROM edges WHERE id = $1",
        edge_id,
    )
    return dict(row) if row else None


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    # -----------------------------------------------------------------------
    # link_entities
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Create a directed, labelled edge between two nodes. "
        "Returns the created edge with canonicalisation hints. "
        "Both src and dst must be active nodes in the same context. "
        "Optional confidence (0..1) and source (manual | llm-inferred | "
        "computed | imported) feed curator weighting."
    ))
    async def link_entities(
        src_id: str,
        dst_id: str,
        label: str,
        context: str,
        ctx: Context,
        properties: dict | None = None,
        confidence: float | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """
        Create an edge from src_id to dst_id.

        Args:
            src_id:          Source node UUID (required).
            dst_id:          Destination node UUID (required).
            label:           Edge label (required).
            context:         Context namespace (required).
            properties:      Optional edge properties.
            confidence:      Optional confidence 0..1 (curator weighting).
            source:          Optional provenance: manual, llm-inferred,
                             computed, or imported.
            idempotency_key: Optional idempotency key.
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        # The context arg is scope-checked only after resolution below
        # (ADR 2026-07-02, F040) — a raw check would reject surface variants
        # that resolve into the scope.
        try:
            require_write(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        # Wave 1 #6: validate the optional provenance fields up front.
        if source is not None and source not in (
                "manual", "llm-inferred", "computed", "imported"):
            return make_error_result(
                "invalid_argument",
                "source must be one of: manual, llm-inferred, computed, imported")
        if confidence is not None and not (0.0 <= confidence <= 1.0):
            return make_error_result(
                "invalid_argument", "confidence must be between 0 and 1")

        # Fetch both endpoints: kind (secret gate), context (scope), status.
        # Also resolve the edge's own context so scope is enforced on the value
        # actually persisted (ADR 2026-07-02: token scopes are canonical).
        from ocellio.canon.resolve import resolve_label
        async with pool.acquire() as conn:
            src = await _fetch_node(conn, src_id)
            dst = await _fetch_node(conn, dst_id)
            canonical_context = (await resolve_label(
                conn, "context", context, strict=True)).canonical

        # ADR 2026-07-02 (token scopes are canonical): enforce scope on the
        # RESOLVED edge context that is actually persisted, so an alias or
        # canonical redirect cannot tag the edge with a context the token was
        # never granted. Checked before the endpoint checks so an out-of-scope
        # context answers permission_denied whether or not the nodes exist — it
        # depends on the arg alone and is therefore no existence oracle. The
        # denial names the RAW arg, so it is no context-name oracle either.
        try:
            check_context(scope, canonical_context, shown=context)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        not_found = make_error_result("not_found", "src or dst node not found")
        if src is None or dst is None:
            return not_found

        # Secret endpoints: non-admins get the same not_found as a missing
        # node — never signal that a secret exists (mirrors get_entity).
        if (is_secret(src["kind"]) or is_secret(dst["kind"])) \
                and scope.permission != "admin":
            return not_found

        # prod-audit B2: the token must be scoped for BOTH endpoints' OWN
        # contexts. Previously link_entities enforced scope only on the
        # caller-supplied `context` arg, so a token scoped to context A could
        # fabricate an edge between two context-B nodes it cannot even read. A
        # scope miss collapses to not_found — never a cross-context existence
        # oracle (mirrors the secret gate above).
        try:
            check_context(scope, src["context"])
            check_context(scope, dst["context"])
        except McpPermissionError:
            return not_found

        # Task 16950805: the endpoints' kinds must lie in the kind scope too,
        # as for the save_entity link targets. Otherwise a kinds=['note'] token
        # anchors edges on a decision it cannot read, and the success next to
        # get_entity's not_found confirms that the id exists.
        if not (kind_in_scope(scope, src["kind"]) and kind_in_scope(scope, dst["kind"])):
            return not_found

        # Endpoints must be active per the tool contract — never anchor a new
        # edge on an archived/merged tombstone (mirrors merge_nodes' guard).
        if src["status"] != "active" or dst["status"] != "active":
            return not_found

        # FIX G: probe for idempotency hit BEFORE calling create_edge.
        # Edge creation never bumps version, so version > 1 is always False.
        # Mirror save_entity: check events table directly.
        pre_existing_edge: bool = False
        stored_key = scoped_idempotency_key(auth.user_id, idempotency_key)
        if stored_key:
            async with pool.acquire() as conn:
                idem_row = await conn.fetchrow(
                    "SELECT 1 FROM events WHERE idempotency_key = $1 "
                    "AND target = 'edge' LIMIT 1",
                    stored_key,
                )
                pre_existing_edge = idem_row is not None

        cmd = CreateEdge(
            src_id=src_id,
            dst_id=dst_id,
            label=label,
            properties=properties or {},
            context=context,
            confidence=confidence,
            idempotency_key=stored_key,
        )
        try:
            result = await create_edge(pool, cmd, actor=auth.actor_id,
                                       source=source or "agent")
        except NotFound as exc:
            return make_error_result("not_found", str(exc))
        except IdempotencyKeyReused:
            # Name the caller's own key, not its stored mcp:<user>: form.
            return make_error_result(
                "invalid_operation", str(IdempotencyKeyReused(idempotency_key)))
        except InvalidOperation as exc:
            return make_error_result("invalid_operation", str(exc))
        except Exception as exc:
            return make_error_result("internal_error", str(exc))

        # Idempotent replay: keys are per user (scoped_idempotency_key), so the core may hand back
        # ANOTHER caller's edge for this key. The endpoint checks above ran on
        # this caller's src/dst, not on that edge. If its endpoints differ, the
        # edge is returned only when get_related could show it to this token
        # (both endpoints visible); otherwise the answer is the one for a key
        # spent on a different operation — the key is taken, the edge (ids,
        # label, properties) stays hidden, nothing was written. Compared as
        # strings on purpose: a differently spelled but equal UUID only costs
        # the extra lookup.
        if (str(result["src_id"]), str(result["dst_id"])) != (src_id, dst_id):
            async with pool.acquire() as conn:
                ends = [await _fetch_node(conn, str(result["src_id"])),
                        await _fetch_node(conn, str(result["dst_id"]))]
            if not all(end is not None and node_visible(scope, end["kind"], end["context"])
                       for end in ends):
                return make_error_result(
                    "invalid_operation", str(IdempotencyKeyReused(idempotency_key)))

        hints = result.get("hints", [])
        idempotent_hit = pre_existing_edge

        edge = {
            "id": _coerce(result["id"]),
            "src_id": _coerce(result["src_id"]),
            "dst_id": _coerce(result["dst_id"]),
            "label": result["label"],
            "properties": props_to_obj(result.get("properties")),
            "context": result.get("context"),
            # v1 read-side default (edges.ts): an unstated confidence reads
            # as 1.0; NULL stays in the column as "unstated".
            "confidence": result["confidence"] if result.get("confidence") is not None else 1.0,
            "source": result.get("source"),
            "version": result.get("version"),
            "valid_from": _coerce(result.get("valid_from")),
        }
        return {
            "edge": edge,
            "hints": hints,
            "idempotent_hit": idempotent_hit,
        }

    # -----------------------------------------------------------------------
    # unlink_entity
    # -----------------------------------------------------------------------

    @mcp.tool(description=(
        "Invalidate an edge (set valid_to = now()). "
        "Does not delete — event log preserves history. "
        "Takes edge_id only (no expected_version)."
    ))
    async def unlink_entity(
        edge_id: str,
        ctx: Context,
    ) -> dict:
        """
        Invalidate an edge by setting valid_to = now().

        Args:
            edge_id: Edge UUID (required).
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_write(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        async with pool.acquire() as conn:
            edge = await _fetch_edge(conn, edge_id)

        edge_missing = make_error_result("not_found", f"edge {edge_id} not found")
        if edge is None:
            return edge_missing

        # Task 06abbce9: an edge the token cannot read answers like a missing
        # edge — a permission_denied would name its context and confirm it.
        try:
            check_context(scope, edge["context"])
        except McpPermissionError:
            return edge_missing

        # Check the endpoints: context and kind scope, then secret.
        async with pool.acquire() as conn:
            src = await _fetch_node(conn, str(edge["src_id"]))
            dst = await _fetch_node(conn, str(edge["dst_id"]))
        src_kind = src["kind"] if src else None
        dst_kind = dst["kind"] if dst else None

        # Task 16950805: an edge touching a node outside the context or kind
        # scope is answered like a missing edge. The edge's own context says
        # nothing about its endpoints (save_entity related gives the edge the
        # new node's context), get_related never shows such an edge to this
        # token, and removing it would rewrite the hidden node's
        # neighbourhood — the parity with link_entities (prod-audit B2).
        for endpoint in (src, dst):
            if endpoint is None:
                continue
            try:
                check_context(scope, endpoint["context"])
            except McpPermissionError:
                return edge_missing
            if not kind_in_scope(scope, endpoint["kind"]):
                return edge_missing

        if (is_secret(src_kind) or is_secret(dst_kind)) and not scope.is_admin():
            return edge_missing

        try:
            result = await invalidate_edge(pool, edge_id, actor=auth.actor_id)
        except NotFound as exc:
            return make_error_result("not_found", str(exc))
        except Exception as exc:
            return make_error_result("internal_error", str(exc))

        return {
            "edge_id": _coerce(result["id"]),
            "valid_to": _coerce(result.get("valid_to")),
        }
