"""Pulse v3 B3: new_since — the new-since-you counters as a pure function over the
ONE event resolution plus the B5 cross-edge list (counter 2 has exactly one
source). Marker missing or older than 14 days → whole window ("Last 14
days")."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web.edge_data import cross_project_edges
from ocellio.web.new_since import new_since
from ocellio.web.pulse_data import resolve_events

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
MARKER = NOW - timedelta(days=2)
PROJECTS = {"pa": "Alpha", "pb": "Beta", "pc": "Gamma", "pq": "Ruhig"}


def _ev(event_type: str, *, hours_ago: float, project: str | None = None,
        **extra) -> dict:
    return {"event_type": event_type, "project_id": project,
            "project_title": PROJECTS.get(project) if project else None,
            "actor": "a1", "source": "agent",
            "created_at": NOW - timedelta(hours=hours_ago), **extra}


def _push(push_id: str, n: int, *, hours_ago: float, project: str, branch: str) -> list[dict]:
    return [_ev("push_received", hours_ago=hours_ago, project=project,
                target_id=push_id, branch=branch) for _ in range(n)]


def _edge(a: str, b: str) -> dict:
    return {"created_at": NOW - timedelta(hours=1),
            "src": {"project_title": PROJECTS[a]}, "dst": {"project_title": PROJECTS[b]}}


EVENTS = [
    _ev("node_created", hours_ago=1, project="pa"),
    _ev("node_created", hours_ago=2, project="pb"),
    _ev("node_created", hours_ago=3, project="pa"),
    _ev("node_created", hours_ago=4),                             # Orphan
    _ev("node_updated", hours_ago=5, project="pc"),
    *_push("push-1", 2, hours_ago=6, project="pa", branch="main"),
    *_push("push-2", 3, hours_ago=7, project="pb", branch="feat/x"),
    _ev("node_created", hours_ago=24 * 3, project="pc"),           # before the marker
    *_push("push-old", 9, hours_ago=24 * 4, project="pc", branch="old"),
]


def _run(since, cross=()):
    return new_since(EVENTS, since=since, now=NOW, cross_edges=list(cross),
                     projects=PROJECTS)


def test_counts_only_events_after_the_marker():
    out = _run(MARKER)
    assert out["since"] == MARKER
    assert out["entities"] == 4
    assert out["entity_projects"] == 2                            # pa, pb — without the orphan
    assert out["commits"] == 5                                    # per commit, not per push
    assert out["commit_top"] == {"project_id": "pb", "project_title": "Beta",
                                 "branch": "feat/x"}


def test_missing_or_stale_marker_means_the_whole_window():
    for marker in (None, NOW - timedelta(days=15)):
        out = _run(marker)
        assert out["since"] is None
        assert out["entities"] == 5
        assert out["entity_projects"] == 3
        assert out["commits"] == 14
        assert out["commit_top"]["branch"] == "old"


def test_per_project_counts_new_feed_rows_and_lists_quiet_projects():
    # Feed rows, not events (owner decision 2026-09-30): pa = one row for two
    # creations + one push, pb = one creation + one push with 3 commits, pc = 1 update.
    out = _run(MARKER)
    assert out["per_project"] == {"pa": 2, "pb": 2, "pc": 1, "pq": 0}


def test_cross_edges_is_the_length_of_the_b5_list_and_pairs_are_ranked():
    cross = [_edge("pa", "pb"), _edge("pc", "pa"), _edge("pb", "pa"), _edge("pb", "pc"),
             _edge("pc", "pa"), _edge("pa", "pb")]
    out = _run(MARKER, cross)
    assert out["cross_edges"] == 6
    # A⇄B three times, A⇄C twice, B⇄C once — undirected, at most two pairs,
    # orientation as at the first occurrence (newest edge first).
    assert out["cross_pairs"] == [("Alpha", "Beta"), ("Gamma", "Alpha")]


def test_nothing_new():
    out = new_since([], since=MARKER, now=NOW, cross_edges=[], projects={})
    assert out == {"since": MARKER, "entities": 0, "entity_projects": 0,
                   "cross_edges": 0, "cross_pairs": [], "commits": 0,
                   "commit_top": None, "per_project": {}}


@pytest.mark.asyncio
async def test_one_resolution_feeds_all_counters(pool, seed_node, seed_edge, seed_event):
    """Interplay: a resolution whose proj_of goes to B5 — the number of
    cross edges is the length of the B5 list with the same since."""
    a = await seed_node(kind="project", title="Alpha")
    b = await seed_node(kind="project", title="Beta")
    ta = await seed_node(kind="task", title="TA")
    tb = await seed_node(kind="task", title="TB")
    await seed_edge(ta, a, label="part_of")
    await seed_edge(tb, b, label="part_of")
    await seed_edge(ta, tb, label="mentions")
    await seed_event(ta, event_type="node_created", actor="a1")
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        since = now - timedelta(hours=1)
        resolved = await resolve_events(conn)
        cross = await cross_project_edges(conn, since=since, limit=None,
                                          proj_of=resolved.proj_of, now=now)
    events, projects = resolved
    out = new_since(events, since=since, now=now, cross_edges=cross, projects=projects)
    assert out["cross_edges"] == len(cross) == 1
    assert out["cross_pairs"] == [("Alpha", "Beta")]
    assert out["entities"] == 1 and out["per_project"] == {a: 1, b: 0}
