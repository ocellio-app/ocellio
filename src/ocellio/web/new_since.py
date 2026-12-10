"""Counters „new since you" for the Puls (Puls v3 B3). Pure function, no DB access.

Reads the ONE event resolution (``pulse_data.resolve_events``) and the
cross-edge list from ``edge_data.cross_project_edges`` — counter 2 has exactly
this one source (plan B3, correction): revoked edges are no longer
connections, and the event limit does not apply there. Separate module instead of
``pulse_data`` because of the 700-line rule.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ocellio.web.pulse_data import condense, marker_since, window_start

_MAX_PAIRS = 2


def _cross_pairs(cross_edges: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """Project pairs of the cross edges, deduplicated undirected, by frequency
    (tie: newest first — the list arrives newest-first), max. 2.
    Orientation as at first occurrence."""
    counts: Counter[frozenset[str]] = Counter()
    first: dict[frozenset[str], tuple[int, tuple[str, str]]] = {}
    for i, e in enumerate(cross_edges):
        pair = (e["src"]["project_title"], e["dst"]["project_title"])
        key = frozenset(pair)
        counts[key] += 1
        first.setdefault(key, (i, pair))
    ranked = sorted(counts, key=lambda k: (-counts[k], first[k][0]))
    return [first[k][1] for k in ranked[:_MAX_PAIRS]]


def _commit_top(pushes: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Largest push in the window (most commits; tie: the newest).
    Push events carry one row per commit, ``target_id`` is the push row."""
    if not pushes:
        return None
    sizes = Counter(e["target_id"] for e in pushes)
    first: dict[str, int] = {}
    for i, e in enumerate(pushes):
        first.setdefault(e["target_id"], i)
    top = min(sizes, key=lambda k: (-sizes[k], first[k]))
    e = pushes[first[top]]
    return {"project_id": e["project_id"], "project_title": e["project_title"],
            "branch": e.get("branch") or ""}


def _home(e: Mapping[str, Any]) -> str | None:
    """Display project of a new entity as in the ``?seit=besuch`` list
    (``knowledge_data.home_project``): a project node is its own
    project, otherwise that of its feed row. A new project without a parent used to be
    „ohne Projekt", while the list showed it as its own (review a45)."""
    return e.get("target_id") if e.get("kind") == "project" else e.get("project_id")


def new_since(events: Sequence[Mapping[str, Any]], *, since: datetime | None,
              now: datetime, cross_edges: Sequence[Mapping[str, Any]],
              projects: Mapping[str, str]) -> dict[str, Any]:
    """Counters „since your last visit".

    - ``since``: the effective marker (``marker_since``) — None means „Letzte 14
      Tage": missing or too old marker, the whole window is counted.
    - ``entities``: node_created after ``since`` of entities that are still
      active (``target_status``; without the field an event counts as active) —
      exactly the list of ``/entities?seit=besuch`` (acceptance a45 question 5: an
      entity archived or merged in the meantime no longer counts);
      ``entity_projects``: distinct projects of these events (without orphans).
    - ``cross_edges``: length of the B5 list in the window — the caller fetches it with
      ``since=window_start(marker, now)`` and ``limit=None`` (``since=None``
      would mean „since the beginning" there); only edges after the
      window start are counted, at most 14 days even without a marker. ``cross_pairs``:
      max. 2 project pairs of the same edges.
    - ``commits``: per commit (push events carry one row per commit), not per
      push; ``commit_top``: project and branch of the largest push.
    - ``per_project``: tile badge „+N" — the visible feed rows after
      ``since`` per project, i.e. the condensed groups from ``condense``
      (every event group, not only „created"; one push = one row, owner
      2026-09-30); every active project is in it."""
    eff = marker_since(since, now)
    fresh = [e for e in events if eff is None or e["created_at"] > eff]
    start = window_start(since, now)
    cross = [e for e in cross_edges if e["created_at"] > start]
    created = [e for e in fresh if e["event_type"] == "node_created"
               and e.get("target_status", "active") == "active"]
    pushes = [e for e in fresh if e["event_type"] == "push_received"]
    per_project = {pid: 0 for pid in projects}
    for g in condense(fresh):
        if g["project_id"] is not None:
            per_project[g["project_id"]] = per_project.get(g["project_id"], 0) + 1
    return {
        "since": eff,
        "entities": len(created),
        "entity_projects": len({_home(e) for e in created} - {None}),
        "cross_edges": len(cross),
        "cross_pairs": _cross_pairs(cross),
        "commits": len(pushes),
        "commit_top": _commit_top(pushes),
        "per_project": per_project,
    }
