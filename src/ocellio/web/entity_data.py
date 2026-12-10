"""Read-only data of entity page v3 (Puls v3 B9, spec §5.5). No write path.

``pages.entity_detail`` stays the entry point (404, secret gate, project redirect,
peek partial); this module holds the building blocks that Puls v3 newly needs:

- connections with who/when from ``edges.created_by``/``created_at`` and the
  cross rule per ADR N5 (project sets disjoint, a sub-project counts one level
  towards its parent project) — the assignment only for the entity and its peers, as in
  the ego mode of /api/graph (``ego_membership``), not for the whole graph;
- the filter ``?verb=alle|cross|in``, applied BEFORE ``group_connections``;
- project, "NEW since you" (marker read only, ``read_pulse_seen``) and the
  meta line;
- the history with localized actions, event color and the link into the graph
  at that point in time.

Secret guardrail as everywhere in the web shell: is_secret_kind in Python over
the fetched rows; secret peers drop out BEFORE anything is counted or the
project assignment is loaded.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, urlencode

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.temporal import edges_active_clause
from ocellio.web import timefmt
from ocellio.web.actors import actor_label
from ocellio.web.connections import ORIGIN_VERBS
from ocellio.web.ego_membership import ego_membership
from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _
from ocellio.web.kind_palette import kind_initial, kind_slug
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import project_color_idx, read_pulse_seen, window_start

# Labels and texts below are English keys, translated on use (task 06b09311).
VERB_FILTERS: tuple[tuple[str, str], ...] = (
    ("alle", N_("All")), ("cross", N_("Other projects")), ("in", N_("Incoming")))

# Empty state per active filter (spec §6: names the filter, offers the reset).
VERB_EMPTY: dict[str, str] = {
    "alle": N_("No connections yet."),
    "cross": N_("No connections to other projects."),
    "in": N_("No incoming connections."),
}

# events.event_type → (action, color class) for the history (spec §5.5 no. 8,
# WP-4 F009). Unknown types appear raw in the color "other". The
# history reads only node events (target = 'node'); edge_created/-invalidated
# carry target = 'edge' and never appear here — hence no "Linked".
_HISTORY_ACTION: dict[str, tuple[str, str]] = {
    "node_created": (N_("Created"), "created"),
    "node_updated": (N_("Updated"), "updated"),
    "node_merged": (N_("Merged"), "other"),
    "node_archived": (N_("Archived"), "other"),
    "revert": (N_("Undone"), "other"),
}

# Node events that raise nodes.version (create_node sets v1; update/archive/
# merge AND node-related reverts count ``version + 1``) — the vN pills derive from them.
_VERSION_EVENTS = frozenset({"node_created", "node_updated", "node_archived",
                             "node_merged", "revert"})
HISTORY_LIMIT = 50

_EDGES_SQL = f"""
SELECT e.id, e.src_id, e.dst_id, e.label, e.created_at, e.created_by,
       n.title AS peer_title, n.kind AS peer_kind, n.id AS peer_id,
       n.status AS peer_status
  FROM edges e
  JOIN nodes n ON n.id = CASE WHEN e.src_id = $1::uuid THEN e.dst_id ELSE e.src_id END
 WHERE {edges_active_clause("$2")}
   AND (e.src_id = $1::uuid OR e.dst_id = $1::uuid)
"""


def parse_verb(raw: str | None) -> str:
    """``?verb=``: a known filter, otherwise "alle"."""
    return raw if raw in VERB_EMPTY else "alle"


def as_of_label(raw: str | None, as_of: datetime | None, now: datetime) -> str | None:
    """As-of banner: a plain date (the date field, read by ``parse_as_of`` as
    00:00 UTC) stays one day — "20.09." instead of "20.09. 02:00" in
    Berlin time; a point in time (history link) shows date and time."""
    if as_of is None:
        return None
    try:
        date.fromisoformat((raw or "").strip())
    except ValueError:
        return timefmt.fmt_datetime(as_of, now=now)
    return timefmt.fmt_date(as_of, now=now)


def verb_href(verb: str, as_of: datetime | None) -> str:
    """Link of a filter pill: keeps ``as_of`` and jumps to the section."""
    params = [("as_of", as_of.isoformat())] if as_of else []
    return "?" + urlencode(params + [("verb", verb)]) + "#verbindungen"


async def load_edges(conn: asyncpg.Connection, node_id: str,
                     as_of: datetime | None) -> list[dict[str, Any]]:
    """Active edges of the entity (or valid at ``as_of``), without secret peers.
    Direction from the entity's point of view; a self-edge counts as outgoing."""
    edges = []
    for r in await conn.fetch(_EDGES_SQL, node_id, as_of):
        if is_secret_kind(r["peer_kind"]):
            continue  # no title, no count, no project assignment
        edges.append({
            "relation": r["label"],
            "direction": "out" if str(r["src_id"]) == node_id else "in",
            "peer_id": str(r["peer_id"]),
            "peer_title": r["peer_title"],
            "peer_kind": r["peer_kind"],
            "peer_status": r["peer_status"],
            "created_at": r["created_at"],
            "created_by": r["created_by"],
        })
    return edges


async def load_membership(conn: asyncpg.Connection, node_id: str,
                          edges: list[dict[str, Any]]) -> ProjectMembership:
    """Project assignment only for the entity and its (visible) peers — the
    result matches the global index for these nodes (test
    test_api_graph_ego_membership) without reading every node."""
    return await ego_membership(conn, [node_id] + [e["peer_id"] for e in edges])


def _display_project(node_id: str,
                     membership: ProjectMembership) -> tuple[str, str] | None:
    """Display project of a peer as in the graph payload: a project node is
    its own project, otherwise ``home`` (most recently updated project)."""
    title = membership.titles.get(node_id)
    if title is not None:
        return node_id, title
    return membership.home(node_id)


def annotate_edges(edges: list[dict[str, Any]], node_id: str, *,
                   membership: ProjectMembership, names: dict[str, str],
                   now: datetime) -> None:
    """Extends each edge in place with cross (ADR N5), the project of the other side
    for the cross badge, actor, time and the kind initial."""
    for e in edges:
        e["cross"] = membership.is_cross(node_id, e["peer_id"])
        home = _display_project(e["peer_id"], membership) if e["cross"] else None
        e["cross_project"] = ({"title": home[1], "pj_idx": project_color_idx(home[0])}
                              if home else None)
        by = e["created_by"]
        e["who"] = actor_label(by, names) if by else None
        e["when"] = timefmt.fmt_ago(e["created_at"], now=now)
        e["when_iso"] = timefmt.iso(e["created_at"])
        e["peer_slug"] = kind_slug(e["peer_kind"])
        e["peer_initial"] = kind_initial(e["peer_kind"])


def filter_edges(edges: list[dict[str, Any]], verb: str) -> list[dict[str, Any]]:
    """``?verb=``: cross = only cross-project, in = only incoming edges."""
    if verb == "cross":
        return [e for e in edges if e["cross"]]
    if verb == "in":
        return [e for e in edges if e["direction"] == "in"]
    return list(edges)


# Provenance line: (verb, edges as (raw label, direction)). The supersession comes
# first — on a phone the provenance sits about 2,200 px lower (a44 review), and
# "superseded by" is the most important warning. Both storage directions count,
# as in the provenance (connections._HOP1_KEYS).
_ORIGIN_LINE: tuple[tuple[str, frozenset[tuple[str, str]]], ...] = (
    (N_("superseded by"), frozenset({("supersedes", "in"), ("superseded_by", "out")})),
    (ORIGIN_VERBS["derived_from"][0], frozenset({("derived_from", "out")})),
    (ORIGIN_VERBS["triggered_by"][0], frozenset({("triggered_by", "out")})),
    (N_("supersedes"), frozenset({("supersedes", "out"), ("superseded_by", "in")})),
)


def origin_line(edges: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Provenance line below the meta line (UX wave A, click dummy §5.5): per
    verb the alphabetically first direct peer — the same one the provenance
    leads with as its main link (``data-trail-step``)."""
    out = []
    for verb, keys in _ORIGIN_LINE:
        candidates = [e for e in edges if (e["relation"], e["direction"]) in keys]
        if candidates:
            first = min(candidates, key=lambda e: (e["peer_title"].lower(), e["peer_id"]))
            out.append({"verb": _(verb), "peer_id": first["peer_id"],
                        "peer_title": first["peer_title"]})
    return out


def project_of(node_id: str,
               membership: ProjectMembership) -> dict[str, Any] | None:
    """Project of the entity for the project tag and breadcrumbs (``home``)."""
    home = membership.home(node_id)
    if home is None:
        return None
    return {"id": home[0], "title": home[1], "pj_idx": project_color_idx(home[0])}


async def is_new_for(conn: asyncpg.Connection, user_id: str, created_at: datetime,
                     now: datetime) -> bool:
    """The "NEW since you" flag: created after the viewer's visit marker; with no marker
    or one older than 14 days the window of the last 14 days applies
    (like pulse and graph). Only reads the marker — only /pulse advances it."""
    return created_at > window_start(await read_pulse_seen(conn, user_id), now)


async def load_history(conn: asyncpg.Connection, node_id: str) -> list[asyncpg.Record]:
    return await conn.fetch(
        "SELECT event_type, actor, created_at, payload FROM events "
        "WHERE target = 'node' AND target_id = $1::uuid "
        f"ORDER BY seq DESC LIMIT {HISTORY_LIMIT}", node_id)


def history_rows(rows: list[asyncpg.Record], *, node_id: str, version: int,
                 names: dict[str, str], now: datetime) -> list[dict[str, Any]]:
    """History rows, newest first. With the whole stream in the window, the
    vN pills count up from v1 (immune to increments without a node event, e.g.
    the source node of a merge); if the window is truncated, it counts best
    effort downwards from ``nodes.version``."""
    bump_count = sum(1 for r in rows if r["event_type"] in _VERSION_EVENTS)
    v = bump_count if len(rows) < HISTORY_LIMIT else version
    out = []
    for r in rows:
        payload = r["payload"]
        payload = payload if isinstance(payload, dict) else json.loads(payload or "{}")
        version_label = None
        if r["event_type"] in _VERSION_EVENTS:
            version_label = f"v{v}"
            v -= 1
        known = _HISTORY_ACTION.get(r["event_type"])
        action, tone = (_(known[0]), known[1]) if known else (r["event_type"], "other")
        when_iso = timefmt.iso(r["created_at"])
        out.append({
            "action": action, "tone": tone,
            "who": actor_label(r["actor"], names) if r["actor"] else "system",
            "when": timefmt.fmt_when(r["created_at"], now=now),
            "when_iso": when_iso,
            "href": f"/graph?as_of={quote(when_iso, safe='')}&focus={node_id}",
            "changed": ", ".join(sorted((payload.get("patch") or {}).keys())),
            "version": version_label})
    return out

