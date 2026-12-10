"""Start view of the Knowledge page without a search (Knowledge v3 a45, spec §5.2 A,
plan B8). Read-only, no write path — hence "Well connected" without
visit counting (ADR G4).

- ``recent_by_project``: "New & changed since {marker} · by project".
- ``latest``: "Recently changed" (without marker or without a change since).
- ``hubs``: "Well connected".
- ``skills``: the skills card.

Commits are missing from the lists: they appear in the pulse as pushes, and every push
would otherwise bring a handful of rows (like the feed and the edge explorer). Secret
guardrail as in ``knowledge_data``: SQL approximation plus ``is_secret_kind`` in
Python over every row, secret peers count in no edge count.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import asyncpg

from ocellio.auth.scope import filter_secrets, is_secret_kind, not_secret_sql
from ocellio.web.actors import actor_label, user_names
from ocellio.web.i18n import gettext as _
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import project_color_idx
from ocellio.web.knowledge_data import edge_counts, home_project, load_membership

_NOT_SECRET_SQL = not_secret_sql()
_COLS = "id::text AS id, kind, title, created_at, updated_at, updated_by"
_NO_COMMIT = "kind IS DISTINCT FROM 'commit'"

# Well connected: per node the active edges by kind of the counterpart — both
# directions, a self-edge once. The kind of the peer decides in Python
# (is_secret_kind) whether the edge counts; project nodes and commits are not
# candidates (a commit with many refs would otherwise be the first hub).
_HUB_SQL = """
SELECT x.nid::text AS id, n.kind, n.title, x.peer_kind, count(*) AS c
  FROM (SELECT e.src_id AS nid, p.kind AS peer_kind
          FROM edges e JOIN nodes p ON p.id = e.dst_id WHERE e.valid_to IS NULL
        UNION ALL
        SELECT e.dst_id, p.kind
          FROM edges e JOIN nodes p ON p.id = e.src_id
         WHERE e.valid_to IS NULL AND e.src_id <> e.dst_id) x
  JOIN nodes n ON n.id = x.nid
 WHERE n.status = 'active' AND n.kind IS DISTINCT FROM 'project'
   AND n.kind IS DISTINCT FROM 'commit'
 GROUP BY x.nid, n.kind, n.title, x.peer_kind
"""


async def _annotate(conn: asyncpg.Connection, rows: Sequence[dict[str, Any]], *,
                    since: datetime | None) -> list[dict[str, Any]]:
    """Rows for the start view: edge count, actor, "NEW" (created after
    ``since``)."""
    edges = await edge_counts(conn, [r["id"] for r in rows])
    names = await user_names(conn) if any(r["updated_by"] for r in rows) else {}
    return [{"id": r["id"], "title": r["title"], "kind": r["kind"],
             "created_at": r["created_at"], "updated_at": r["updated_at"],
             "is_new": since is not None and r["created_at"] > since,
             "who": actor_label(r["updated_by"], names) if r["updated_by"] else None,
             "edge_n": edges.get(r["id"], 0)} for r in rows]


def _group(pid: str | None, title: str, rows: list[dict[str, Any]], *,
           since: datetime) -> dict[str, Any]:
    new_n = sum(1 for r in rows if r["created_at"] > since)
    return {"id": pid, "title": title,
            "pj_idx": project_color_idx(pid) if pid else None,
            "new_n": new_n, "changed_n": len(rows) - new_n, "total": len(rows),
            "latest": rows[0]["updated_at"], "rows": rows}


async def recent_by_project(conn: asyncpg.Connection, *, since: datetime,
                            membership: ProjectMembership | None = None,
                            per_project: int = 4, max_projects: int = 3,
                            ) -> dict[str, Any]:
    """Active, non-secret nodes with ``updated_at > since``, grouped by
    display project (``home_project``). Projects by number of changes, then by
    the most recent; at most ``max_projects`` (rest as ``more_projects``), per
    group at most ``per_project`` rows (rest as ``more_n``). Nodes without a
    project form ``orphan`` at the end and do not count as projects."""
    fetched = await conn.fetch(
        f"SELECT {_COLS} FROM nodes WHERE status = 'active' AND {_NOT_SECRET_SQL} "
        f"AND {_NO_COMMIT} AND updated_at > $1 ORDER BY updated_at DESC, id DESC", since)
    rows = filter_secrets([dict(r) for r in fetched])
    if membership is None:
        membership = await load_membership(conn)
    by_project: dict[str | None, list[dict[str, Any]]] = {}
    titles: dict[str | None, str] = {None: _("No project")}
    for r in rows:
        home = home_project(membership, r["id"])
        pid = home[0] if home else None
        if home:
            titles[pid] = home[1]
        by_project.setdefault(pid, []).append(r)

    groups = [_group(pid, titles[pid], rs, since=since)
              for pid, rs in by_project.items() if pid is not None]
    groups.sort(key=lambda g: (-g["total"], -g["latest"].timestamp(), g["title"].lower()))
    shown = groups[:max_projects]
    orphan = (_group(None, titles[None], by_project[None], since=since)
              if None in by_project else None)
    for g in shown + ([orphan] if orphan else []):
        g["more_n"] = max(0, g["total"] - per_project)
        g["rows"] = await _annotate(conn, g["rows"][:per_project], since=since)
    return {"groups": shown, "more_projects": max(0, len(groups) - max_projects),
            "orphan": orphan, "total": len(rows)}


async def latest(conn: asyncpg.Connection, *, limit: int = 10) -> list[dict[str, Any]]:
    """"Recently changed": the most recently changed active nodes, without commits."""
    fetched = await conn.fetch(
        f"SELECT {_COLS} FROM nodes WHERE status = 'active' AND {_NOT_SECRET_SQL} "
        f"AND {_NO_COMMIT} ORDER BY updated_at DESC, id DESC LIMIT $1", limit)
    return await _annotate(conn, filter_secrets([dict(r) for r in fetched]), since=None)


async def hubs(conn: asyncpg.Connection, *, limit: int = 4) -> list[dict[str, Any]]:
    """"Well connected" (ADR G4): active nodes by number of active edges to
    visible peers, without project nodes, without commits and without secrets —
    secrets neither as candidate nor as counted peer. Tie: by
    title."""
    totals: dict[str, dict[str, Any]] = {}
    for r in await conn.fetch(_HUB_SQL):
        if is_secret_kind(r["kind"]) or is_secret_kind(r["peer_kind"]):
            continue
        hub = totals.setdefault(r["id"], {"id": r["id"], "title": r["title"],
                                          "kind": r["kind"], "n": 0})
        hub["n"] += r["c"]
    ranked = sorted(totals.values(), key=lambda h: (-h["n"], h["title"].lower(), h["id"]))
    return ranked[:limit]


async def skills(conn: asyncpg.Connection, *, names: int = 3) -> dict[str, Any] | None:
    """Skills card: number of active skills and the most recently changed names;
    None without skills (the card is omitted)."""
    rows = await conn.fetch(
        "SELECT title FROM nodes WHERE status = 'active' AND kind = 'skill' "
        "ORDER BY updated_at DESC, id DESC")
    if not rows:
        return None
    return {"n": len(rows), "names": [r["title"] for r in rows[:names]]}
