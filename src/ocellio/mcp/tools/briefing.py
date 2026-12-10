"""ocellio.mcp.tools.briefing — context_load(mode="briefing") (FR-2).

Task 06b088ca, owner 2026-11-28: "a mode on context_load". The recent-activity
list of context_load drowned in mass imports; a session start needs what
matters instead:

  focus_projects    projects with properties.focus_class = "focus"
  waiting           open tasks with any properties.needs_<who> = true
                    (needs_owner, needs_owner, needs_root …), with the keys
  latest_handoffs   newest handoff fact (session_type = "handoff") that is
                    part_of each focus project
  proposed_decisions decisions with properties.status = "proposed"

Every section honours the token's contexts, kinds and the secret rule, is
capped at SECTION_CAP rows newest first, and reports its real total.
"""
from __future__ import annotations

import asyncpg

from ocellio.auth.scope import Scope, not_secret_sql
from ocellio.mcp.formatting import node_to_preview, props_to_obj

SECTION_CAP = 20
# Default property selection of a briefing; property_keys overrides it.
DEFAULT_KEYS = ["status", "priority", "bucket", "focus_class", "session_date", "outcome"]
_CLOSED = ("done", "closed", "cancelled", "canceled", "rejected", "archived", "superseded")
_COLS = "n.id, n.kind, n.title, n.body, n.properties, n.context, n.status, n.version, n.updated_at"


def _scope_where(scope: Scope, context: str | None, params: list) -> str:
    conds = ["n.status = 'active'", not_secret_sql("n")]
    if context is not None:
        params.append(context)
        conds.append(f"n.context = ${len(params)}")
    elif scope.contexts:
        params.append(list(scope.contexts))
        conds.append(f"n.context = ANY(${len(params)}::text[])")
    if scope.kinds:
        params.append(list(scope.kinds))
        conds.append(f"n.kind = ANY(${len(params)}::text[])")
    return " AND ".join(conds)


async def _section(conn: asyncpg.Connection, scope: Scope, context: str | None,
                   extra: str, order: str = "n.updated_at DESC",
                   extra_params: tuple = ()) -> tuple[list[dict], int]:
    params: list = list(extra_params)
    where = _scope_where(scope, context, params) + f" AND {extra}"
    total = await conn.fetchval(f"SELECT count(*) FROM nodes n WHERE {where}", *params)
    rows = await conn.fetch(
        f"SELECT {_COLS} FROM nodes n WHERE {where} ORDER BY {order} LIMIT {SECTION_CAP}",
        *params)
    return [dict(r) for r in rows], total


async def load_briefing(conn: asyncpg.Connection, scope: Scope, context: str | None,
                        preview_chars: int, property_keys: list[str] | None) -> dict:
    keys = DEFAULT_KEYS if property_keys is None else property_keys

    def view(rows: list[dict]) -> list[dict]:
        return [node_to_preview(r, preview_chars, keys) for r in rows]

    focus, focus_total = await _section(
        conn, scope, context, "n.kind = 'project' AND n.properties->>'focus_class' = 'focus'")

    waiting, waiting_total = await _section(
        conn, scope, context,
        "n.kind = 'task' AND coalesce(n.properties->>'status', '') <> ALL($1::text[]) "
        "AND EXISTS (SELECT 1 FROM jsonb_each_text(n.properties) kv "
        r"WHERE kv.key LIKE 'needs\_%' AND kv.value = 'true')",
        extra_params=(list(_CLOSED),))
    waiting_view = view(waiting)
    for item, row in zip(waiting_view, waiting):
        props = props_to_obj(row["properties"]) or {}
        item["needs"] = sorted(k for k, v in props.items()
                               if k.startswith("needs_") and v is True)

    handoffs = []
    if focus:
        params: list = [[r["id"] for r in focus]]
        where = _scope_where(scope, context, params)
        rows = await conn.fetch(
            f"""SELECT DISTINCT ON (e.dst_id) e.dst_id AS project_id, {_COLS}
                  FROM edges e JOIN nodes n ON n.id = e.src_id
                 WHERE e.valid_to IS NULL AND e.label = 'part_of'
                   AND e.dst_id = ANY($1::uuid[])
                   AND n.kind = 'fact' AND n.properties->>'session_type' = 'handoff'
                   AND {where}
                 ORDER BY e.dst_id, n.created_at DESC""", *params)
        for r in rows:
            item = node_to_preview(dict(r), preview_chars, keys)
            item["project_id"] = str(r["project_id"])
            handoffs.append(item)

    decisions, decisions_total = await _section(
        conn, scope, context,
        "n.kind = 'decision' AND n.properties->>'status' = 'proposed'")

    return {
        "focus_projects": {"total": focus_total, "items": view(focus)},
        "waiting": {"total": waiting_total, "items": waiting_view},
        "latest_handoffs": {"total": len(handoffs), "items": handoffs},
        "proposed_decisions": {"total": decisions_total, "items": view(decisions)},
    }
