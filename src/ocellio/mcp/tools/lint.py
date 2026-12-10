"""ocellio.mcp.tools.lint (parity C3) — lint_graph: graph health report.

Reports orphans (no active edges), stale (not updated in N days), weak (exactly one
active edge), and duplicate titles (v1's normalize-then-group, ADR-version-aware).
Read scope; scope + secret filtered. Read-only — no mutations (the Curator proposes
the fixes; lint just surfaces them).

FR-4 (task 06b088cb, owner 2026-11-28: "agents/MCP only"): kinds /
exclude_kinds filter, limit / offset page each list, and summary carries the
real totals. Expected noise stays out: stale skips skills, commits and closed
tasks; weak and orphans skip nodes migrated within grace_days; duplicate
commits are grouped by sha, not by title.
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
    is_secret,
    make_error_result,
    peer_join,
    peer_visible_sql,
    require_read,
)
from ocellio.mcp.server import _resolve_auth_from_ctx

_NOT_SECRET = not_secret_sql("n")
_CAP = 100
_MAX_LIMIT = 500
_CLOSED = ["done", "closed", "cancelled", "canceled", "rejected", "archived", "superseded"]

# Port of v1 findDuplicateTitles normalize (entities.ts:483-507): ADR-version aware,
# so v1/v2 of the same decision stay distinct (legitimate supersedes, not a dup).
_PREFIX_VER = re.compile(r"^\s*adr\s*v?(\d+)(?:\s*\([^)]*\))?\s*[:\-—]", re.I)
_SUFFIX_VER = re.compile(r"\s*\(v(\d+)\)\s*$", re.I)
_ADR_PREFIX = re.compile(r"^\s*adr(\s*v?\d+)?(\s*\([^)]*\))?\s*[:\-—]\s*", re.I)
_SUFFIX_STRIP = re.compile(r"\s*\(v\d+\)\s*$", re.I)
_WS = re.compile(r"\s+")
_EDGE_PUNCT = re.compile(r"^[\W_]+|[\W_]+$", re.U)


def _normalize_title(raw: str) -> str:
    t = raw.lower()
    version = ""
    m = _PREFIX_VER.search(t)
    if m:
        version = "v" + m.group(1)
    else:
        m2 = _SUFFIX_VER.search(t)
        if m2:
            version = "v" + m2.group(1)
    t = _ADR_PREFIX.sub("", t)
    t = _SUFFIX_STRIP.sub("", t)
    t = _WS.sub(" ", t).strip()
    t = _EDGE_PUNCT.sub("", t)
    return f"{version}|{t}" if version else t


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "Graph health report: orphans (no active edges), stale (not updated in "
        "stale_days, default 30), weak (single active edge), and duplicate titles. "
        "Filter with kinds / exclude_kinds; page with limit (default 100, max 500) "
        "and offset; summary holds the real totals. Stale skips skills, commits "
        "and closed tasks; weak/orphans skip nodes migrated within grace_days "
        "(default 7); duplicate commits are matched by sha. "
        "Read scope; scoped to the token's contexts; secrets excluded. Read-only."
    ))
    async def lint_graph(ctx: Context, context: str | None = None,
                         stale_days: int = 30, kinds: list[str] | None = None,
                         exclude_kinds: list[str] | None = None, limit: int = _CAP,
                         offset: int = 0, grace_days: int = 7) -> dict:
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

        stale_days = max(1, min(stale_days, 365))
        limit = max(1, min(limit, _MAX_LIMIT))
        offset = max(0, offset)
        grace_days = max(0, min(grace_days, 365))
        base = ["n.status = 'active'", _NOT_SECRET]
        params: list = []
        if context is not None:
            params.append(context)
            base.append(f"n.context = ${len(params)}")
        elif scope.contexts:
            params.append(scope.contexts)
            base.append(f"n.context = ANY(${len(params)}::text[])")
        if scope.kinds:  # honor a kind-scoped token (parity with every other read tool)
            params.append(scope.kinds)
            base.append(f"n.kind = ANY(${len(params)}::text[])")
        if kinds:
            params.append(kinds)
            base.append(f"n.kind = ANY(${len(params)}::text[])")
        if exclude_kinds:
            params.append(exclude_kinds)
            base.append(f"NOT (n.kind = ANY(${len(params)}::text[]))")
        bw = " AND ".join(base)
        # Task 06abbcea: only edges to nodes the token can see count, or a
        # "weak" node with its one edge to a hidden node confirms that edge.
        # The peer filter gets its own parameter list: stale and duplicate
        # queries below share `params` and must not see these extra values.
        edge_params = list(params)
        visible = peer_visible_sql(scope, "p", edge_params)
        # FR-4: a node migrated within grace_days has no edges yet by design.
        edge_params.append(grace_days)
        # ISO dates compare as text, so a malformed value can never break the
        # query with a cast error; coalesce: without migrated_at the test is
        # NULL, and NOT NULL would drop every node.
        fresh = (r"NOT coalesce(n.properties->>'migrated_at' ~ "
                 r"'^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])' AND "
                 "left(n.properties->>'migrated_at', 10) <= to_char(now(), 'YYYY-MM-DD') AND "
                 f"left(n.properties->>'migrated_at', 10) > to_char(now() - "
                 f"make_interval(days => ${len(edge_params)}), 'YYYY-MM-DD'), false)")
        active_edges = (f"SELECT 1 FROM edges e {peer_join('n.id')} WHERE e.valid_to IS NULL "
                        f"AND (e.src_id = n.id OR e.dst_id = n.id) AND {visible}")
        edge_count = (f"(SELECT count(*) FROM edges e {peer_join('n.id')} "
                      f"WHERE e.valid_to IS NULL "
                      f"AND (e.src_id = n.id OR e.dst_id = n.id) AND {visible})")

        cols = "n.id, n.title, n.kind, n.context"
        orphan_where = f"{bw} AND {fresh} AND NOT EXISTS ({active_edges})"
        weak_where = f"{bw} AND {fresh} AND {edge_count} = 1"
        stale_params = [*params, stale_days, _CLOSED]
        stale_where = (f"{bw} AND n.updated_at < now() - make_interval(days => ${len(params)+1}) "
                       "AND n.kind NOT IN ('skill', 'commit') "
                       f"AND NOT (n.kind = 'task' AND coalesce(n.properties->>'status', '') "
                       f"= ANY(${len(params)+2}::text[]))")
        page = f"LIMIT {limit} OFFSET {offset}"

        async with pool.acquire() as conn:
            async def listing(where: str, order: str, args: list):
                total = await conn.fetchval(f"SELECT count(*) FROM nodes n WHERE {where}", *args)
                rows = await conn.fetch(
                    f"SELECT {cols} FROM nodes n WHERE {where} ORDER BY {order} {page}", *args)
                return rows, total
            orphans, orphans_total = await listing(orphan_where, "n.updated_at DESC", edge_params)
            weak, weak_total = await listing(weak_where, "n.updated_at DESC", edge_params)
            stale, stale_total = await listing(stale_where, "n.updated_at ASC", stale_params)
            # Wave 1 #7 (v1 e71ad18): audit-trail facts legitimately share
            # titles across calls — exclude them from duplicate detection only.
            title_rows = await conn.fetch(
                f"SELECT n.id, n.title, n.kind, n.properties->>'sha' AS sha FROM nodes n "
                f"WHERE {bw} AND (n.properties->>'audit_kind' IS DISTINCT FROM 'tool-call')",
                *params)

        groups: dict[str, dict] = {}
        for r in title_rows:
            if is_secret(r["kind"]):  # canonical guard (unaccent) over the SQL approximation
                continue
            # FR-4: commits share titles across branches; the same commit is
            # the same sha. A commit without sha is not compared at all.
            if r["kind"] == "commit":
                key = f"sha:{r['sha']}" if r["sha"] else ""
            else:
                key = _normalize_title(r["title"] or "")
            if not key:
                continue
            g = groups.get(key)
            if g:
                g["ids"].append(str(r["id"]))
            else:
                groups[key] = {"title": r["title"], "ids": [str(r["id"])]}
        all_dups = sorted((g for g in groups.values() if len(g["ids"]) > 1),
                          key=lambda g: len(g["ids"]), reverse=True)
        dups = all_dups[offset:offset + min(limit, 50)]

        def items(rows):
            return [{"id": str(r["id"]), "title": r["title"], "kind": r["kind"],
                     "context": r["context"]} for r in rows if not is_secret(r["kind"])]

        return {
            "summary": {"orphans": orphans_total, "weak": weak_total,
                        "stale": stale_total, "duplicate_titles": len(all_dups),
                        "limit": limit, "offset": offset},
            "orphans": items(orphans), "weak": items(weak), "stale": items(stale),
            "duplicate_titles": dups, "stale_days": stale_days, "grace_days": grace_days,
        }
