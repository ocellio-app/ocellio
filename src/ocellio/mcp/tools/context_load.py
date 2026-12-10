"""
ocellio.mcp.tools.context_load — context_load tool (S2-D, wave 1 #2).

Session-start warm-up: recent active nodes (optionally across all accessible
contexts), the kinds/relations registries, the caller identity, and a hint —
so an agent's mandatory first call replaces 2–3 follow-ups.

Output fields:
  context        — the requested context, or "all" when omitted
  total_active   — count BEFORE secret drop (tells agent how many are hidden)
  returned       — count after secret-drop and limit
  nodes          — preview dicts (body_preview/body_length/body_truncated)
  kinds          — schema_registry rows (scope='kind'), prevalence-ordered
  relations      — schema_registry rows (scope='relation')
  user           — {name, is_admin, permission} of the caller. is_admin is the
                   admin *user* role (users.is_admin AND is_active) that gates
                   skill and agent-binding writes; permission is the token's
                   effective permission (read / write / admin) after the
                   user's and owner's ceiling.
  hint           — how to get full bodies

mode="briefing" (FR-2, task 06b088ca, owner 2026-11-28) replaces `nodes` with
`briefing` (focus projects, open tasks waiting for someone, latest handoff per
focus project, proposed decisions — see tools/briefing.py). property_keys
picks which properties come back in either mode ([] = none).
"""
from __future__ import annotations

import asyncpg
from mcp.server.fastmcp import FastMCP, Context

from ocellio.auth.scope import not_secret_sql
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    is_secret,
    make_error_result,
    require_read,
)
from ocellio.mcp.formatting import node_to_preview, PREVIEW_LEN
from ocellio.mcp.server import _resolve_auth_from_ctx
from ocellio.mcp.tools.briefing import load_briefing

_REGISTRY_CAP = 50


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:
    @mcp.tool(description=(
        "Session-start warm-up: recent active nodes plus the kinds/relations "
        "registries and the caller identity. Omit context to load across all "
        "contexts the token can see. body_preview defaults to 400 chars — "
        "pass body_preview_chars (0..2000) to adjust; 0 = metadata only. "
        "mode='briefing' returns instead: focus projects, open tasks with a "
        "needs_<who>=true property, the latest handoff per focus project and "
        "proposed decisions. property_keys picks which properties come back "
        "([] = none). Use get_entity for a full body."
    ))
    async def context_load(
        ctx: Context,
        context: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
        body_preview_chars: int | None = None,
        mode: str = "recent",
        property_keys: list[str] | None = None,
    ) -> dict:
        """
        Return recent active nodes plus registries and identity.

        Args:
            context:            Context namespace. Omit to load across all
                                contexts the token can see.
            kinds:              Optional list of kinds to filter by.
            limit:              Max nodes to return (default 50, max 200).
            body_preview_chars: Chars of body per node (default 400, max
                                2000; 0 = no previews, metadata only).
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
        if mode not in ("recent", "briefing"):
            return make_error_result("invalid_argument",
                                     "mode must be 'recent' or 'briefing'")

        limit = max(1, min(limit, 200))
        preview_chars = (PREVIEW_LEN if body_preview_chars is None
                         else max(0, min(body_preview_chars, 2000)))

        # FIX C: scope.kinds injection — restrict to the token's allowed kinds.
        # Truthiness, not `is not None`: a stored [] is unrestricted like None
        # (auth/scope.py, task 16950805); read as a filter it hid every node.
        effective_kinds: list[str] | None
        if scope.kinds:
            effective_kinds = ([k for k in kinds if k in scope.kinds]
                               if kinds else list(scope.kinds))
        else:
            effective_kinds = kinds

        # FIX F: SQL secret-exclusion predicate so LIMIT applies to visible rows.
        # Belt-and-suspenders: Python is_secret() filter retained after fetch.
        secret_excl = "AND " + not_secret_sql()
        admin_token = scope.permission == "admin"

        # Wave 1 #2: optional context — explicit beats token scope beats all.
        clauses = ["status = 'active'"]
        params: list = []
        if context is not None:
            params.append(context)
            clauses.append(f"context = ${len(params)}")
        elif scope.contexts:
            params.append(scope.contexts)
            clauses.append(f"context = ANY(${len(params)}::text[])")
        # Distinguish "no kind filter" (None) from "empty intersection" ([]):
        # an empty kinds∩scope.kinds must return nothing, never drop the
        # filter and leak the whole context (kind-scope enforcement hole).
        if effective_kinds is not None:
            if effective_kinds:
                params.append(effective_kinds)
                clauses.append(f"kind = ANY(${len(params)})")
            else:
                clauses.append("FALSE")
        where = " AND ".join(clauses)

        async with pool.acquire() as conn:
            # FIX F: total_active for non-admins excludes secrets (count-delta leak).
            total_row = await conn.fetchrow(
                f"SELECT COUNT(*) AS cnt FROM nodes WHERE {where}"
                + ("" if admin_token else f" {secret_excl}"), *params)
            rows = await conn.fetch(
                f"SELECT id, kind, title, body, properties, context, status, "
                f"version, updated_at FROM nodes WHERE {where} {secret_excl} "
                f"ORDER BY updated_at DESC LIMIT ${len(params) + 1}",
                *params, limit)
            registry_rows = await conn.fetch(
                "SELECT scope, name, observed_count, status FROM schema_registry "
                "WHERE scope IN ('kind', 'relation') "
                "ORDER BY observed_count DESC")
            user_row = None
            if getattr(auth, "user_id", None):
                user_row = await conn.fetchrow(
                    "SELECT name, is_admin, is_active FROM users WHERE id = $1::uuid",
                    auth.user_id)
            briefing = (await load_briefing(conn, scope, context, preview_chars,
                                            property_keys)
                        if mode == "briefing" else None)

        total_active = total_row["cnt"] if total_row else 0
        visible = [dict(r) for r in rows if not is_secret(r["kind"])]

        def registry(scope_name: str) -> list[dict]:
            out = [{"name": r["name"], "observed_count": r["observed_count"],
                    "status": r["status"]}
                   for r in registry_rows if r["scope"] == scope_name
                   and not is_secret(r["name"])]
            return out[:_REGISTRY_CAP]

        # Honest context label: explicit beats the token's effective scope
        # beats "all" — a scoped token never sees a misleading "all".
        ctx_label = (context if context is not None
                     else (list(scope.contexts) if scope.contexts else "all"))
        out = {
            "context": ctx_label,
            "total_active": total_active,
            "returned": len(visible),
            "nodes": [node_to_preview(n, preview_chars, property_keys) for n in visible],
            "kinds": registry("kind"),
            "relations": registry("relation"),
            # is_admin mirrors the write gates (is_admin_user), not the token
            # permission: an admin user's write token may write skills, a bot's
            # admin-scoped token may not (incident 06b08474).
            "user": {"name": (user_row["name"] if user_row else auth.actor_id),
                     "is_admin": bool(user_row and user_row["is_admin"]
                                      and user_row["is_active"]),
                     "permission": scope.permission},
            "hint": (f"Nodes carry body_preview (first {preview_chars} chars; "
                     "adjust via body_preview_chars). Call get_entity for the "
                     "full body."),
        }
        if briefing is not None:
            del out["nodes"], out["returned"]
            out["mode"] = "briefing"
            out["briefing"] = briefing
        return out
