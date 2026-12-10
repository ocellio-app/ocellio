"""
ocellio.mcp.tools.search — search_entities tool (S2-D).

Hybrid semantic + lexical search delegating to S2-B search().
Enforces read scope, context/kind scoping, and secret filtering.

Multi-context token contract: if scope.contexts is set (non-empty — a stored
[] is unrestricted like None, task 16950805), inject it as contexts= filter
into the S2-B search() call.  The agent cannot escape its context even
without an explicit context param. scope.kinds follows the same rule.
"""
from __future__ import annotations

import uuid as _uuid
from typing import Any

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.auth.scope import Scope
from ocellio.canon.relations import canonical_filter
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    is_secret,
    make_error_result,
    peer_join,
    peer_visible_sql,
    require_read,
)
from ocellio.mcp.formatting import PREVIEW_LEN, pick_properties, props_to_obj, truncate_body
from ocellio.mcp.server import _resolve_auth_from_ctx
from ocellio.retrieval.search import search as _search


def _props_of(node: dict) -> Any:
    """Decoded properties of a raw retrieval row. Filters and the response
    read the same object through props_to_obj, so a hit can never pass a
    filter on one parse rule and be rendered with another (F042)."""
    return props_to_obj(node.get("properties"))


async def _ids_with_relation(pool: asyncpg.Pool, node_ids: list[str],
                             relation: str, direction: str,
                             target_id: str | None, scope: Scope) -> set[str]:
    """Which of node_ids currently carry an active edge matching has_relation
    (wave 1 #3) to a node the token can see (task 06abbcea). One query for
    the whole candidate set."""
    out_cond = "e.src_id = x.id" + (" AND e.dst_id = $3::uuid" if target_id else "")
    in_cond = "e.dst_id = x.id" + (" AND e.src_id = $3::uuid" if target_id else "")
    if direction == "out":
        dir_cond = out_cond
    elif direction == "in":
        dir_cond = in_cond
    else:
        dir_cond = f"(({out_cond}) OR ({in_cond}))"
    args: list = [node_ids, relation]
    if target_id:
        args.append(target_id)
    visible = peer_visible_sql(scope, "p", args)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT x.id FROM unnest($1::uuid[]) AS x(id) "
            f"WHERE EXISTS (SELECT 1 FROM edges e {peer_join('x.id')} "
            f"WHERE e.valid_to IS NULL AND e.label = $2 AND {dir_cond} AND {visible})",
            *args)
    return {str(r["id"]) for r in rows}


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:
    @mcp.tool(description=(
        "Hybrid semantic + lexical search over the knowledge graph. "
        "Inject scope.contexts automatically if token is context-scoped. "
        "Optional exact-match attributes filter (AND), has_relation filter "
        "({relation, direction?, target_id?}), body_preview_chars, and "
        "property_keys (which properties come back; [] = none). "
        "Eval snapshots (properties.is_eval=true) are excluded unless "
        "include_eval=true. Results include body_preview; use get_entity "
        "for full body."
    ))
    async def search_entities(
        query: str,
        ctx: Context,
        context: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 10,
        rerank: bool = True,
        attributes: dict | None = None,
        has_relation: dict | None = None,
        include_eval: bool = False,
        body_preview_chars: int | None = None,
        property_keys: list[str] | None = None,
    ) -> dict:
        """
        Search for nodes matching *query*.

        Args:
            query:              Search query (required).
            context:            Optional context filter (single context).
            kinds:              Optional list of kinds to restrict results.
            limit:              Max results (default 10, max 100).
            rerank:             Apply cross-encoder reranking (default True).
            attributes:         Exact-match filter on top-level property
                                values, AND'd. Example: {"priority": "high"}.
            has_relation:       Restrict to nodes with a matching active edge:
                                {relation, direction: out|in|any, target_id?}.
            include_eval:       Include properties.is_eval=true snapshots.
            body_preview_chars: Chars of body per hit (default 400, max 2000;
                                0 = metadata only).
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
            # FIX C: the kinds filter needs no check here — for a kind-scoped
            # token the intersection below enforces the scope (empty
            # intersection → empty result), an unrestricted token may ask for
            # any kind.
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 100))

        # Wave 1 #3: validate the optional filters up front — a malformed
        # target_id must yield a clean envelope, not an asyncpg DataError.
        if has_relation is not None:
            if not isinstance(has_relation, dict) or not has_relation.get("relation"):
                return make_error_result(
                    "invalid_argument", "has_relation needs at least {relation}")
            hr_direction = has_relation.get("direction") or "any"
            if hr_direction not in ("out", "in", "any"):
                return make_error_result(
                    "invalid_argument", "has_relation.direction must be out|in|any")
            hr_target = has_relation.get("target_id")
            if hr_target:
                try:
                    _uuid.UUID(str(hr_target))
                except (ValueError, TypeError):
                    return make_error_result(
                        "invalid_argument", "has_relation.target_id must be a UUID")
        preview_chars = (PREVIEW_LEN if body_preview_chars is None
                         else max(0, min(body_preview_chars, 2000)))

        # Multi-context enforcement: inject scope.contexts when token is scoped.
        effective_contexts: list[str] | None
        if context is not None:
            # Explicit single context — wrap as list for search API.
            effective_contexts = [context]
        elif scope.contexts:
            # Token-scoped, no explicit context — restrict to token's contexts.
            effective_contexts = scope.contexts
        else:
            effective_contexts = None

        # FIX C: scope.kinds injection — restrict to the token's allowed kinds.
        # If scope.kinds is set, the effective kinds are the intersection of
        # requested kinds and allowed kinds. An empty intersection returns no results.
        # Truthiness, not `is not None`: a stored [] is unrestricted like None
        # (auth/scope.py, task 16950805) and must not read as "no kind allowed".
        effective_kinds: list[str] | None
        if scope.kinds:
            if kinds:
                effective_kinds = [k for k in kinds if k in scope.kinds]
            else:
                effective_kinds = list(scope.kinds)
            # Empty intersection → no results (return early, consistent with context handling).
            if not effective_kinds:
                return {
                    "query": query,
                    "returned": 0,
                    "hits": [],
                }
        else:
            effective_kinds = kinds

        # Post-filters (attributes / has_relation / is_eval) prune AFTER the
        # hybrid search — overfetch so a filtered query can still fill the
        # limit. The retrieval contract (§3) stays untouched.
        filtered = bool(attributes or has_relation or not include_eval)
        fetch_limit = min(max(limit * 3, 30), 150) if filtered else limit

        hits = await _search(
            pool,
            embedder,
            query,
            contexts=effective_contexts,
            kinds=effective_kinds,
            limit=fetch_limit,
            rerank=rerank,
            reranker=None,  # use stub/no-op; real reranker injected from settings in prod
            # The overfetch headroom feeds the post-filters, NOT the
            # cross-encoder — cap rerank input at 2x the caller's limit.
            rerank_top_k=min(limit * 2, fetch_limit),
        )

        # Secret filter
        visible_hits = [h for h in hits if not is_secret(h.node.get("kind"))]

        # Eval snapshots are noise for normal recall — v1 convention
        # (properties.is_eval), excluded unless explicitly requested.
        if not include_eval:
            visible_hits = [
                h for h in visible_hits
                if _props_of(h.node).get("is_eval") not in (True, "true")]

        if attributes:
            visible_hits = [
                h for h in visible_hits
                if all(_props_of(h.node).get(k) == v
                       for k, v in attributes.items())]

        if has_relation and visible_hits:
            # FR-5: an old relation name filters on its canonical one.
            hr_relation, hr_direction = canonical_filter(has_relation["relation"],
                                                         hr_direction)
            matching = await _ids_with_relation(
                pool, [str(h.node["id"]) for h in visible_hits],
                hr_relation, hr_direction,
                has_relation.get("target_id"), scope)
            visible_hits = [h for h in visible_hits
                            if str(h.node["id"]) in matching]

        visible_hits = visible_hits[:limit]

        result_hits = []
        for h in visible_hits:
            node = h.node
            body = node.get("body") or ""
            result_hits.append({
                "node": {
                    "id": str(node.get("id", "")),
                    "kind": node.get("kind"),
                    "title": node.get("title"),
                    "body_preview": (None if preview_chars == 0
                                     else truncate_body(node.get("body"),
                                                        preview_chars)),
                    "body_length": len(body),
                    "body_truncated": len(body) > preview_chars,
                    "properties": pick_properties(_props_of(node), property_keys),
                    "context": node.get("context"),
                    "version": node.get("version"),
                },
                "score": h.score,
                "lexical_rank": h.lexical_rank,
                "vector_rank": h.vector_rank,
            })

        return {
            "query": query,
            "returned": len(result_hits),
            "hits": result_hits,
        }
