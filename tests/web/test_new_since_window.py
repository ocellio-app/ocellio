"""Review a40, finding 1: counter 2 (cross edges) stays within the window.

Without a marker or with a marker older than 14 days the label reads „Letzte 14
Tage" — then the cross edges may also come only from these 14 days, like
entities and commits (``resolve_events`` days=14). ``window_start`` is the
window start for the B5 fetch; ``new_since`` additionally counts only edges in the
window, so that a list fetched too far back does not inflate the headline number."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web.edge_data import cross_project_edges
from ocellio.web.new_since import new_since
from ocellio.web.pulse_data import MARKER_MAX_AGE, resolve_events, window_start

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
PROJECTS = {"pa": "Alpha", "pb": "Beta"}


def _cross(*, days_ago: float) -> dict:
    return {"created_at": NOW - timedelta(days=days_ago),
            "src": {"project_title": "Alpha"}, "dst": {"project_title": "Beta"}}


def test_window_start_is_the_marker_or_fourteen_days_back():
    marker = NOW - timedelta(days=2)
    assert window_start(marker, NOW) == marker
    assert window_start(None, NOW) == NOW - MARKER_MAX_AGE
    assert window_start(NOW - timedelta(days=20), NOW) == NOW - MARKER_MAX_AGE


@pytest.mark.parametrize("marker", [None, NOW - timedelta(days=20)])
def test_old_cross_edge_does_not_count_without_a_valid_marker(marker):
    out = new_since([], since=marker, now=NOW,
                    cross_edges=[_cross(days_ago=30), _cross(days_ago=1)],
                    projects=PROJECTS)
    assert out["since"] is None                                   # „Letzte 14 Tage"
    assert out["cross_edges"] == 1
    assert out["cross_pairs"] == [("Alpha", "Beta")]


def test_cross_edge_before_the_marker_does_not_count():
    out = new_since([], since=NOW - timedelta(days=2), now=NOW,
                    cross_edges=[_cross(days_ago=3)], projects=PROJECTS)
    assert out["cross_edges"] == 0 and out["cross_pairs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_days", [None, 20])
async def test_b5_fetch_with_window_start_skips_old_edges(pool, seed_node, seed_edge,
                                                          marker_days):
    """Interplay wired as in a41: B5 with ``since=window_start(...)``
    and ``limit=None`` — a 30-day-old cross edge does not count."""
    a = await seed_node(kind="project", title="Alpha")
    b = await seed_node(kind="project", title="Beta")
    ta = await seed_node(kind="task", title="TA")
    tb = await seed_node(kind="task", title="TB")
    await seed_edge(ta, a, label="part_of")
    await seed_edge(tb, b, label="part_of")
    old = await seed_edge(ta, tb, label="mentions")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET created_at = now() - interval '30 days' "
                           "WHERE id = $1::uuid", old)
        now = await conn.fetchval("SELECT now()")
        marker = None if marker_days is None else now - timedelta(days=marker_days)
        resolved = await resolve_events(conn)
        cross = await cross_project_edges(conn, since=window_start(marker, now),
                                          limit=None, proj_of=resolved.proj_of, now=now)
    events, projects = resolved
    out = new_since(events, since=marker, now=now, cross_edges=cross, projects=projects)
    assert cross == [] and out["cross_edges"] == 0
