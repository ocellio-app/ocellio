"""ocellio.mcp.tools.skills (parity C1) — list_skills / load_skill.

Skills are kind='skill' nodes (body = Markdown, properties = {name, description,
version, category, trigger_phrases}). load_skill matches name → trigger → BM25
(four-tier, v1 parity); two active skills of the same name make the name tier
answer skill_ambiguous (ADR-AZ 06aca125). Read scope; kind-scoped to 'skill'; context defaults to the
token's first allowed context.
"""
from __future__ import annotations

import json

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    check_kind,
    make_error_result,
    require_read,
)
from ocellio.mcp.server import _resolve_auth_from_ctx
from ocellio.mcp.skill_match import match_skill
from ocellio.retrieval.search import search


def _default_context(scope, context: str | None) -> str | None:
    if context is not None:
        return context
    return scope.contexts[0] if scope.contexts else None


def _props(node: dict) -> dict:
    """asyncpg returns jsonb as a string (no codec registered) — normalise to dict."""
    p = node.get("properties")
    if isinstance(p, str):
        try:
            return json.loads(p)
        except (ValueError, TypeError):
            return {}
    return p if isinstance(p, dict) else {}


def _index(node: dict) -> dict:
    p = _props(node)
    return {"id": str(node["id"]), "name": p.get("name") or node.get("title"),
            "description": p.get("description"), "version": p.get("version"),
            "category": p.get("category"),
            "trigger_phrases": p.get("trigger_phrases") or [],
            "context": node.get("context")}


def _candidate(node: dict) -> dict:
    """One entry of a skill_ambiguous name-duplicate list."""
    i = _index(node)
    return {"id": i["id"], "name": i["name"], "version": i["version"],
            "context": i["context"]}


def _full(node: dict) -> dict:
    out = _index(node)
    out["body"] = node.get("body")
    return out


async def _list_skill_nodes(pool: asyncpg.Pool, context: str | None) -> list[dict]:
    sql = ("SELECT id, kind, title, body, properties, context FROM nodes "
           "WHERE kind = 'skill' AND status = 'active'")
    params: list = []
    if context is not None:
        params.append(context)
        sql += " AND context = $1"
    sql += " ORDER BY updated_at DESC"
    async with pool.acquire() as conn:
        nodes = [dict(r) for r in await conn.fetch(sql, *params)]
    for n in nodes:  # decode jsonb-as-string so match_skill sees real dicts
        n["properties"] = _props(n)
    return nodes


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "List available skills — compact index (name, description, version, category, "
        "trigger_phrases), no body. Context defaults to the token's first context. Read scope."
    ))
    async def list_skills(ctx: Context, context: str | None = None) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        try:
            require_read(auth.scope)
            if context is not None:
                check_context(auth.scope, context)
            check_kind(auth.scope, "skill")
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))
        nodes = await _list_skill_nodes(pool, _default_context(auth.scope, context))
        skills = [_index(n) for n in nodes]
        return {"skills": skills, "count": len(skills),
                "hint": "load_skill(query) — by exact name, trigger phrase, or fuzzy query — returns the full body."}

    @mcp.tool(description=(
        "Load a skill by exact name, exact trigger phrase, or fuzzy query (four-tier: "
        "name → trigger → BM25). Returns the full skill body + match_tier. Two "
        "active skills with the same name answer skill_ambiguous with the "
        "candidates. Read scope."
    ))
    async def load_skill(query: str, ctx: Context, context: str | None = None) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        try:
            require_read(auth.scope)
            if context is not None:
                check_context(auth.scope, context)
            check_kind(auth.scope, "skill")
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))
        if not query or not query.strip():
            return make_error_result("invalid_input", "query is required")

        eff = _default_context(auth.scope, context)
        nodes = await _list_skill_nodes(pool, eff)
        m = match_skill(query, nodes)
        if m["kind"] == "match":
            if len(m.get("name_hits") or ()) > 1:  # ADR-AZ 06aca125: no silent shadowing
                return make_error_result(
                    "skill_ambiguous", "multiple active skills share this name",
                    {"candidates": [_candidate(n) for n in m["name_hits"]]})
            return {"skill": _full(m["node"]), "match_tier": m["tier"]}

        # Tier 3 — BM25 (lexical) over kind='skill'. rerank off: deterministic top-k.
        hits = await search(pool, embedder, query, contexts=[eff] if eff else None,
                            kinds=["skill"], limit=3, rerank=False)
        if len(hits) == 1:
            return {"skill": _full(hits[0].node), "match_tier": "bm25"}
        if len(hits) > 1:
            return make_error_result("skill_ambiguous", "multiple skills match this query",
                                     {"candidates": [_index(h.node)["name"] for h in hits]})
        return make_error_result("skill_not_found", "no skill matches this query",
                                 {"candidates": m.get("candidates", [])})
