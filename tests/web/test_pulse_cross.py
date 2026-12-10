"""Pulse v3 B2: resolve_events reads the edge ends from the ``edges`` table
(a merge re-hangs edges without an edge event), marks edge events with the
project of the other side and ``is_cross`` per ADR N5 and passes the
project sets through as ``proj_of``. The a38 prefilter follows the same source:
SQL never excludes more than the loop."""
from __future__ import annotations

import copy
import json
import pickle
from datetime import datetime, timedelta
from uuid import UUID

import asyncpg
import pytest
from uuid_extensions import uuid7

from ocellio.core.merge import merge_nodes
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import ResolvedEvents, resolve_events


async def _link(pool: asyncpg.Pool, src: str, dst: str, *, label: str = "mentions",
                at: datetime | None = None) -> str:
    """Edge + edge_created event like core.edges (payload ends as text)."""
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO edges (id, src_id, dst_id, label, properties, context,
                                  source, last_event_seq)
               VALUES ($1::uuid,$2::uuid,$3::uuid,$4,'{}'::jsonb,'dev','agent',0)""",
            eid, src, dst, label)
        await _edge_event(conn, eid, "edge_created", at=at,
                          payload={"src_id": src, "dst_id": dst, "label": label})
    return eid


async def _edge_event(conn: asyncpg.Connection, edge_id: str, event_type: str, *,
                      at: datetime | None = None, payload: dict | None = None) -> None:
    """Edge event; without ``payload`` like edge_invalidated (pre_image only)."""
    await conn.execute(
        """INSERT INTO events (id, event_type, target, target_id, payload, context,
                               actor, source, created_at)
           VALUES ($1::uuid,$2,'edge',$3::uuid,$4::jsonb,'dev','a1','agent',
                   coalesce($5::timestamptz, now()))""",
        str(uuid7()), event_type, edge_id,
        json.dumps(payload or {"pre_image": {"valid_to": None}}), at)


async def _projects(seed_node, seed_edge) -> dict[str, str]:
    """A and B standalone; S is a sub-project of A. One task in each."""
    ids = {}
    for key, title in (("A", "Alpha"), ("B", "Beta"), ("S", "Sub")):
        ids[key] = await seed_node(kind="project", title=title)
    await seed_edge(ids["S"], ids["A"], label="part_of")
    for key in ("A", "B", "S"):
        ids[f"in_{key}"] = await seed_node(kind="task", title=f"Task {key}")
        await seed_edge(ids[f"in_{key}"], ids[key], label="part_of")
    return ids


def _edge_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e["kind"] == "edge"]


@pytest.mark.asyncio
async def test_edge_events_carry_other_side_and_cross_flag(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    loose = await seed_node(kind="concept", title="Lose")
    await _link(pool, ids["in_A"], ids["in_B"])                # cross
    await _link(pool, ids["in_S"], ids["in_A"])                # child ↔ parent: not cross
    await _link(pool, ids["in_A"], loose)                      # orphan end: not cross
    await _link(pool, ids["in_A"], ids["B"])                   # foreign project node: cross
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    by_title = {e["title"]: e for e in _edge_events(events)}
    ab = by_title["Task A ↔ Task B"]
    assert ab["is_cross"] is True
    assert ab["project_id"] == ids["A"]
    assert (ab["dst_project_id"], ab["dst_project_title"]) == (ids["B"], "Beta")
    sa = by_title["Task S ↔ Task A"]
    assert sa["is_cross"] is False and sa["dst_project_id"] == ids["A"]
    lo = by_title["Task A ↔ Lose"]
    assert lo["is_cross"] is False
    assert lo["dst_project_id"] is None and lo["dst_project_title"] is None
    to_proj = by_title["Task A ↔ Beta"]
    assert to_proj["is_cross"] is True and to_proj["dst_project_id"] == ids["B"]


@pytest.mark.asyncio
async def test_shared_membership_is_not_cross(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    both = await seed_node(kind="document", title="Geteilt")
    await seed_edge(both, ids["A"], label="part_of")
    await seed_edge(both, ids["B"], label="part_of")
    await _link(pool, both, ids["in_B"])
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    (e,) = _edge_events(events)
    assert e["is_cross"] is False


@pytest.mark.asyncio
async def test_ends_come_from_the_edges_table_after_a_merge(pool, seed_node, seed_edge):
    """A merge re-hangs the edge from ``old`` to ``new`` without an edge event —
    the payload still names ``old``, the table ``new``."""
    ids = await _projects(seed_node, seed_edge)
    old = await seed_node(kind="task", title="Vorher")
    new = await seed_node(kind="task", title="Nachher")
    await seed_edge(new, ids["B"], label="part_of")
    await _link(pool, old, ids["in_A"])
    await merge_nodes(pool, UUID(new), UUID(old), actor="a1", source="agent")
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    (e,) = _edge_events(events)
    assert e["title"] == "Nachher ↔ Task A"
    assert e["target_id"] == new
    assert e["project_id"] == ids["B"] and e["is_cross"] is True


@pytest.mark.asyncio
async def test_prefilter_follows_the_table_when_a_commit_was_merged_away(
        pool, seed_node, seed_edge):
    """a38 invariant after B2: payload source is a commit, by merge the
    edge now hangs on a task. The loop shows it (table) — so the
    SQL must not filter it away, as the old payload prefilter would have done."""
    ids = await _projects(seed_node, seed_edge)
    commit = await seed_node(kind="commit", title="feat: weg")
    task = await seed_node(kind="task", title="Aufnehmer")
    await _link(pool, commit, ids["in_A"], label="implements")
    await merge_nodes(pool, UUID(task), UUID(commit), actor="a1", source="agent")
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    assert [e["title"] for e in _edge_events(events)] == ["Aufnehmer ↔ Task A"]


@pytest.mark.asyncio
async def test_prefilter_drops_edges_whose_table_source_became_a_commit(
        pool, seed_node, seed_edge, seed_event):
    """Conversely: payload source is a task that was merged into a commit.
    The loop discards the edge (commit source per table); the
    SQL sees the same source and does not let it use up the limit."""
    ids = await _projects(seed_node, seed_edge)
    task = await seed_node(kind="task", title="Aufgegangen")
    commit = await seed_node(kind="commit", title="feat: Ziel")
    await _link(pool, task, ids["in_A"])
    await merge_nodes(pool, UUID(commit), UUID(task), actor="a1", source="agent")
    await seed_event(ids["in_B"], event_type="node_updated", actor="a1", source="agent",
                     created_at=datetime.now().astimezone() - timedelta(days=1))
    async with pool.acquire() as conn:
        resolved = await resolve_events(conn, limit=1)
    events, _ = resolved
    assert [e["title"] for e in events] == ["Task B"]
    assert resolved.truncated is False


@pytest.mark.asyncio
async def test_invalidated_and_reverted_edges_stay_out_of_the_feed(
        pool, seed_node, seed_edge):
    """ADR G3: revoked and withdrawn edges stay invisible in the Pulse feed
    — even now that their ends would be resolvable via the table."""
    ids = await _projects(seed_node, seed_edge)
    eid = await _link(pool, ids["in_A"], ids["in_B"])
    other = await _link(pool, ids["in_B"], ids["in_A"])
    async with pool.acquire() as conn:
        await _edge_event(conn, eid, "edge_invalidated")
        await _edge_event(conn, other, "revert")
        events, _ = await resolve_events(conn)
    assert [e["event_type"] for e in _edge_events(events)] == ["edge_created"] * 2


@pytest.mark.asyncio
async def test_edges_to_secret_nodes_stay_invisible(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    sec = await seed_node(kind="Se-cret", title="Schlüssel")
    await _link(pool, ids["in_A"], sec)
    await _link(pool, sec, ids["in_B"])
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    assert _edge_events(events) == []
    assert all("Schlüssel" not in e["title"] for e in events)


@pytest.mark.asyncio
async def test_resolved_carries_proj_of_for_reuse(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    async with pool.acquire() as conn:
        resolved = await resolve_events(conn)
    m = resolved.proj_of
    assert isinstance(m, ProjectMembership)
    assert m.projects_of(ids["in_S"]) == {ids["S"], ids["A"]}
    assert m.is_cross(ids["in_A"], ids["in_B"]) is True
    events, projects = resolved                                 # still a 2-tuple
    assert set(projects) == {ids["A"], ids["B"], ids["S"]}


def test_resolved_events_keep_proj_of_through_copy_and_pickle():
    """Round trip of the object itself (pattern a38, later caching)."""
    m = ProjectMembership(primary={"n": ("p", "P")}, sets={"n": frozenset({"p"})},
                          titles={"p": "P"})
    orig = ResolvedEvents([{"title": "A"}], {"p": "P"}, truncated=False, proj_of=m)
    for clone in (copy.copy(orig), copy.deepcopy(orig), pickle.loads(pickle.dumps(orig))):
        assert tuple(clone) == tuple(orig)
        assert clone.truncated is False
        assert clone.proj_of.projects_of("n") == {"p"}
    legacy = ResolvedEvents([], {}, truncated=True)             # legacy caller without proj_of
    assert legacy.proj_of is None
    assert pickle.loads(pickle.dumps(legacy)).proj_of is None
