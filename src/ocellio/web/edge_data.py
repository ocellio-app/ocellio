"""Read-only edge aggregation for pulse v3: B5 (cross-project edges)
and B6 (edge explorer of the project page, a43). No write path.

``cross_project_edges`` is the ONE source for cross-project edges:
counter 2 ("Verbindungen zwischen Projekten"), the "Zwischen Projekten" block,
tile tag ``⇄ n``, project stat 2 and the explorer filter ``cross`` — so the number
and the list always match. The source is the ``edges`` table, not the event
stream: revoked edges are no longer connections, and the event limit of the
feed resolution does not apply here.

``edge_explorer`` lists the edges of ONE project for the edge explorer
(spec §5.4): active ones and ones ended in the last 90 days, with event,
source, validity and rationale. Its filter ``cross`` is the same rule
as ``cross_project_edges(project_id=…)`` (``_keeps``).

Secret guardrail as everywhere in the web shell: is_secret_kind in Python over
the fetched rows, never as a SQL predicate. Edges with a secret end are dropped
BEFORE counting or capping — their number would otherwise reveal the
existence of the secret.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.web.actors import system_actor
from ocellio.web.edge_rows import end_view, explorer_row, when_short
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import (
    _project_index,
    _user_names,
    project_color_idx,
    source_label,
    window_start,
)

# Active, both ends active (archiving does not invalidate edges), without part_of
# (structure, not a connection). The cross rule needs the project sets and
# therefore runs in Python.
_CROSS_SQL = """
SELECT e.id, e.label, e.src_id, e.dst_id, e.created_at, e.created_by, e.source,
       e.valid_from, e.valid_to, e.confidence, e.last_event_seq,
       s.kind AS src_kind, s.title AS src_title,
       d.kind AS dst_kind, d.title AS dst_title
  FROM edges e
  JOIN nodes s ON s.id = e.src_id AND s.status = 'active'
  JOIN nodes d ON d.id = e.dst_id AND d.status = 'active'
 WHERE e.valid_to IS NULL AND e.label <> 'part_of'
   AND ($1::timestamptz IS NULL OR e.created_at > $1)
 ORDER BY e.created_at DESC, e.id
"""


def _end(node_id: Any, title: str, kind: str | None,
         proj_of: ProjectMembership) -> dict[str, Any]:
    home = proj_of.home(node_id)
    pid, ptitle = home if home else (None, None)
    return {"id": str(node_id), "title": title, "kind": kind,
            "project_id": pid, "project_title": ptitle,
            "pj_idx": project_color_idx(pid) if pid else None}


def _keeps(r: asyncpg.Record, proj_of: ProjectMembership,
           project_id: str | None) -> bool:
    if is_secret_kind(r["src_kind"]) or is_secret_kind(r["dst_kind"]):
        return False
    # Interpretation (plan B5): edges with a commit source are missing as in the feed and in
    # the explorer default — the push line stands in for them.
    if r["src_kind"] == "commit":
        return False
    if not proj_of.is_cross(r["src_id"], r["dst_id"]):
        return False
    if project_id is not None:
        return project_id in (proj_of.projects_of(r["src_id"])
                              | proj_of.projects_of(r["dst_id"]))
    return True


async def cross_project_edges(conn: asyncpg.Connection, *,
                              project_id: str | None = None,
                              since: datetime | None = None,
                              limit: int | None = 50,
                              proj_of: ProjectMembership | None = None,
                              now: datetime | None = None) -> list[dict[str, Any]]:
    """Active cross-project edges (ADR N5: project sets of both ends
    disjoint, a sub-project counts one level towards its parent project), newest first.

    ``project_id``: only edges where the project is in the set of one end.
    ``since``: only ``created_at > since``. ``limit=None``: all.
    ``proj_of``: pass through the project assignment from ``resolve_events`` instead of
    reloading nodes and part_of edges (one resolution per request).

    Row: ``{id, label, created_at, rel, src, dst, actor_label, source_label}``
    with ``src``/``dst`` = ``{id, title, kind, project_id, project_title,
    pj_idx}`` (display project of the end). Direction as stored."""
    if proj_of is None:
        proj_of, _visible, _projects = await _project_index(conn)
    rows = [r for r in await conn.fetch(_CROSS_SQL, since)
            if _keeps(r, proj_of, project_id)]
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        return []
    if now is None:
        now = await conn.fetchval("SELECT now()")
    names = await _user_names(conn)
    out: list[dict[str, Any]] = []
    for r in rows:
        actor = r["created_by"]
        out.append({
            "id": str(r["id"]), "label": r["label"], "created_at": r["created_at"],
            "rel": when_short(r["created_at"], now),
            "src": _end(r["src_id"], r["src_title"], r["src_kind"], proj_of),
            "dst": _end(r["dst_id"], r["dst_title"], r["dst_kind"], proj_of),
            "actor_label": (system_actor(actor) or names.get(actor, actor)
                            if actor else None),
            "source_label": source_label(r["source"])})
    return out


# ---- B6: edge explorer (a43) ------------------------------------------------
EXPLORER_MODES: tuple[str, ...] = ("alle", "cross", "neu", "curator")
EXPLORER_PAGE = 50
# Ended edges stay in the explorer for this long (grey, "revoked").
ENDED_WINDOW = timedelta(days=90)

# Candidates: active or ended in the window, one end among the members
# or the tombstones that were merged into a member. Ends of any status
# (a merge ends edges at its tombstone); what is active must have active
# ends — Python filters that, like the secret rule. src/dst = ANY uses
# the indexes edges_src_idx/edges_dst_idx.
_TOMBSTONES_SQL = """
SELECT id FROM nodes WHERE status = 'merged' AND merged_into = ANY($1::uuid[])
"""
_EXPLORER_SQL = """
SELECT e.id, e.label, e.src_id, e.dst_id, e.created_at, e.created_by, e.source,
       e.valid_from, e.valid_to, e.last_event_seq,
       s.kind AS src_kind, s.title AS src_title, s.status AS src_status,
       s.merged_into AS src_merged_into, sm.kind AS src_merged_kind,
       d.kind AS dst_kind, d.title AS dst_title, d.status AS dst_status,
       d.merged_into AS dst_merged_into, dm.kind AS dst_merged_kind
  FROM edges e
  JOIN nodes s ON s.id = e.src_id
  JOIN nodes d ON d.id = e.dst_id
  LEFT JOIN nodes sm ON sm.id = s.merged_into
  LEFT JOIN nodes dm ON dm.id = d.merged_into
 WHERE (e.valid_to IS NULL OR e.valid_to > $2)
   AND (e.src_id = ANY($1::uuid[]) OR e.dst_id = ANY($1::uuid[]))
 ORDER BY e.created_at DESC, e.id
"""
_CREATED_SQL = """
SELECT target_id, id, seq, event_type, actor, source FROM events
 WHERE target = 'edge' AND event_type = 'edge_created' AND target_id = ANY($1::uuid[])
"""
_PROPOSALS_SQL = """
SELECT id, action_type, payload, confidence, status, target_refs FROM proposals
 WHERE status IN ('approved', 'auto_applied', 'reverted')
   AND payload->>'applied_event_id' = ANY($1::text[])
"""


class _Ends:
    """Project sets of the ends of an explorer row: a tombstone without its own
    set (its part_of edges were re-pointed or ended by the merge) counts
    with the set of its merge target."""

    def __init__(self, proj_of: ProjectMembership):
        self.proj_of = proj_of

    def home_id(self, r: Mapping[str, Any], side: str) -> Any:
        own = r[f"{side}_id"]
        if self.proj_of.projects_of(own) or r[f"{side}_merged_into"] is None:
            return own
        return r[f"{side}_merged_into"]

    def sets(self, r: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
        return (self.proj_of.projects_of(self.home_id(r, "src")),
                self.proj_of.projects_of(self.home_id(r, "dst")))


def _listed(r: Mapping[str, Any], ends: _Ends, project_id: str, *,
            with_commits: bool) -> bool:
    # A tombstone merged into a secret counts like a secret
    # end: "(merged)" without a link would reveal the hidden target.
    if any(is_secret_kind(r[f"{side}_{col}"]) for side in ("src", "dst")
           for col in ("kind", "merged_kind")):
        return False
    # Membership is structure, not a connection — it appears under "Inhalt
    # nach Art" (spec §5.4: part_of onto the project; likewise onto any other).
    if r["label"] == "part_of" and r["dst_kind"] == "project":
        return False
    if not with_commits and r["src_kind"] == "commit":
        return False
    if r["valid_to"] is None and not (r["src_status"] == r["dst_status"] == "active"):
        return False
    src_set, dst_set = ends.sets(r)
    return project_id in src_set | dst_set


def _mode_tests(ends: _Ends, project_id: str, start: datetime,
                ) -> dict[str, Callable[[Mapping[str, Any]], bool]]:
    """The four filters. Ended edges only under "Alle" (spec §5.4) — the
    others count what exists: "Zwischen Projekten" is B5 (``_keeps``,
    project stat 2), "Neu seit dir" lists all new edges with one end in the
    project (stat 1, by contrast, counts history rows, addendum 06ac8ffb)."""
    def active(r: Mapping[str, Any]) -> bool:
        return r["valid_to"] is None
    return {
        "alle": lambda r: True,
        "cross": lambda r: (active(r) and r["label"] != "part_of"
                            and _keeps(r, ends.proj_of, project_id)),
        "neu": lambda r: active(r) and r["created_at"] > start,
        "curator": lambda r: active(r) and r["source"] == "curator",
    }


def _cross_of(r: Mapping[str, Any], ends: _Ends, project_id: str,
              ) -> tuple[str | None, tuple[str, str] | None]:
    """(side of the counterpart, its display project) of a cross edge per
    ADR N5, else (None, None). The counterpart is the end outside the
    project — the row still stays in stored direction. part_of
    is structure, never cross (like B5 and the filter ``cross``)."""
    if r["label"] == "part_of":
        return None, None
    src_set, dst_set = ends.sets(r)
    if not (src_set and dst_set and src_set.isdisjoint(dst_set)):
        return None, None
    side = "src" if project_id not in src_set else "dst"
    return side, ends.proj_of.home(ends.home_id(r, side))


async def _merge_targets(conn: asyncpg.Connection,
                         rows: list[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    ids = {str(r[f"{side}_merged_into"]) for r in rows for side in ("src", "dst")
           if r[f"{side}_status"] == "merged" and r[f"{side}_merged_into"]}
    if not ids:
        return {}
    return {str(t["id"]): {"id": str(t["id"]), "title": t["title"],
                           "secret": is_secret_kind(t["kind"])}
            for t in await conn.fetch("SELECT id, title, kind FROM nodes "
                                      "WHERE id = ANY($1::uuid[])", list(ids))}


async def _proposals(conn: asyncpg.Connection,
                     event_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Curator proposals per generating event (``payload.applied_event_id``),
    with ``targets`` in target_refs order for ``explain`` — secret targets
    only as "(verborgen)"."""
    if not event_ids:
        return {}
    props = [dict(p) for p in await conn.fetch(_PROPOSALS_SQL, event_ids)]
    refs = {r for p in props for r in p["target_refs"]}
    nodes = {r["id"]: r for r in await conn.fetch(
        "SELECT id, title, kind FROM nodes WHERE id = ANY($1::uuid[])", list(refs))}
    out: dict[str, dict[str, Any]] = {}
    for p in props:
        # jsonb arrives as text without a codec (the web shell does not import core).
        raw = p["payload"]
        p["payload"] = raw if isinstance(raw, dict) else json.loads(raw)
        p["targets"] = [{"id": str(ref),
                         "title": ("(verborgen)" if is_secret_kind(nodes[ref]["kind"])
                                   else nodes[ref]["title"]) if ref in nodes
                         else "(unbekannt)"} for ref in p["target_refs"]]
        out[p["payload"]["applied_event_id"]] = p
    return out


async def edge_explorer(conn: asyncpg.Connection, project_id: str, *,
                        mode: str = "alle", since: datetime | None = None,
                        is_admin: bool = False, limit: int = EXPLORER_PAGE,
                        offset: int = 0, with_commits: bool = False,
                        proj_of: ProjectMembership | None = None,
                        now: datetime | None = None) -> dict[str, Any]:
    """Edges of the project for the edge explorer (spec §5.4, plan B6).

    ``mode``: alle | cross | neu | curator (unknown → alle). ``since``:
    the visit marker as with ``new_since`` — "neu" means after the effective
    marker, without a marker (or with one older than 14 days) in the last 14 days.
    ``with_commits``: also list edges with a commit source (default off, like
    the feed and content groups). ``proj_of``: pass through the project assignment of the
    event resolution (one resolution per request).

    Return ``{rows, total, counts, fresh, mode, neighbours}``: ``rows`` the
    page [offset, offset+limit) newest first, ``total`` the number in the chosen
    filter, ``counts`` the number per filter, ``fresh`` of those the new ones per filter
    (like "Neu seit dir" — pulse counter 2 names ``fresh["cross"]`` of its
    target, acceptance a43), ``neighbours`` the display projects
    of the counterparts of all edges in the filter ``cross``, most frequent first
    (tie: newest edge first) — project stat 2 thus needs no
    scan of the whole graph. Rows: ``edge_rows.explorer_row``."""
    if mode not in EXPLORER_MODES:
        mode = "alle"
    if proj_of is None:
        proj_of, _visible, _projects = await _project_index(conn)
    if now is None:
        now = await conn.fetchval("SELECT now()")
    ends = _Ends(proj_of)
    members = [nid for nid, sets in proj_of.sets.items() if project_id in sets]
    members += [str(r["id"]) for r in await conn.fetch(_TOMBSTONES_SQL, members)]
    rows = [r for r in await conn.fetch(_EXPLORER_SQL, members, now - ENDED_WINDOW)
            if _listed(r, ends, project_id, with_commits=with_commits)]
    start = window_start(since, now)
    tests = _mode_tests(ends, project_id, start)
    counts = {m: sum(1 for r in rows if test(r)) for m, test in tests.items()}
    fresh = {m: sum(1 for r in rows if test(r) and tests["neu"](r))
             for m, test in tests.items()}
    neighbours: Counter[str] = Counter()
    for r in rows:
        if tests["cross"](r):
            _side, home = _cross_of(r, ends, project_id)
            if home:
                neighbours[home[1]] += 1
    page = [r for r in rows if tests[mode](r)][offset:offset + limit]
    created = {str(e["target_id"]): e for e in await conn.fetch(
        _CREATED_SQL, [r["id"] for r in page])} if page else {}
    ended_seqs = [r["last_event_seq"] for r in page if r["valid_to"] is not None]
    ended = {e["seq"]: e for e in await conn.fetch(
        "SELECT seq, event_type FROM events WHERE seq = ANY($1::bigint[])",
        ended_seqs)} if ended_seqs else {}
    props = await _proposals(conn, [str(created[str(r["id"])]["id"]) for r in page
                                    if r["source"] == "curator" and str(r["id"]) in created])
    targets = await _merge_targets(conn, page)
    names = await _user_names(conn)
    out = []
    for r in page:
        ev = created.get(str(r["id"]))
        side, home = _cross_of(r, ends, project_id)
        out.append(explorer_row(
            r, src=_explorer_end(r, "src", targets), dst=_explorer_end(r, "dst", targets),
            cross_side=side, cross_home=home, created=ev,
            ended=ended.get(r["last_event_seq"]) if r["valid_to"] is not None else None,
            prop=props.get(str(ev["id"])) if ev else None, names=names,
            is_admin=is_admin, since=start, now=now))
    return {"rows": out, "total": counts[mode], "counts": counts, "fresh": fresh,
            "mode": mode,
            "neighbours": [title for title, _n in neighbours.most_common()]}


def _explorer_end(r: Mapping[str, Any], side: str,
                  targets: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    merged = r[f"{side}_merged_into"] if r[f"{side}_status"] == "merged" else None
    return end_view(r[f"{side}_id"], r[f"{side}_title"], r[f"{side}_kind"],
                    merged_into=targets.get(str(merged)) if merged else None)
