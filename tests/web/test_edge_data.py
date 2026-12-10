"""Puls v3 B5: cross_project_edges — the ONE source for cross-project
edges (counter 2, "Between projects", tile tag, project stat, explorer
filter). From the edges table: active, both ends active, without part_of, without
commit source; cross per ADR N5; secret ends dropped AND not counted."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from ocellio.web import edge_data
from ocellio.web.edge_data import cross_project_edges
from ocellio.web.pulse_data import project_color_idx, resolve_events


async def _projects(seed_node, seed_edge) -> dict[str, str]:
    """A and B standalone, S sub-project of A; one task in each."""
    ids = {}
    for key, title in (("A", "Alpha"), ("B", "Beta"), ("S", "Sub")):
        ids[key] = await seed_node(kind="project", title=title)
    await seed_edge(ids["S"], ids["A"], label="part_of")
    for key in ("A", "B", "S"):
        ids[f"in_{key}"] = await seed_node(kind="task", title=f"Task {key}")
        await seed_edge(ids[f"in_{key}"], ids[key], label="part_of")
    return ids


async def _set_edge(pool, eid: str, *, created_at: datetime | None = None,
                    created_by: str | None = None, source: str | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE edges SET created_at = coalesce($2, created_at), "
            "created_by = coalesce($3, created_by), source = coalesce($4, source) "
            "WHERE id = $1::uuid", eid, created_at, created_by, source)


async def _db_now(pool) -> datetime:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT now()")


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_lists_cross_edges_in_both_directions_with_both_ends(
        pool, seed_node, seed_edge, seed_user):
    ids = await _projects(seed_node, seed_edge)
    uid = await seed_user()
    now = await _db_now(pool)
    ab = await seed_edge(ids["in_A"], ids["in_B"], label="mentions")
    ba = await seed_edge(ids["in_B"], ids["in_S"], label="depends_on")
    await _set_edge(pool, ab, created_at=now - timedelta(hours=2), created_by=uid,
                    source="agent")
    await _set_edge(pool, ba, created_at=now - timedelta(hours=1), created_by="curator",
                    source="curator")
    async with pool.acquire() as conn:
        rows = await cross_project_edges(conn)
    assert [r["id"] for r in rows] == [ba, ab]                  # newest first
    first, second = rows
    assert first["label"] == "depends_on"
    assert first["src"] == {"id": ids["in_B"], "title": "Task B", "kind": "task",
                            "project_id": ids["B"], "project_title": "Beta",
                            "pj_idx": project_color_idx(ids["B"])}
    assert first["dst"]["id"] == ids["in_S"]
    assert (first["dst"]["project_id"], first["dst"]["project_title"]) == (ids["S"], "Sub")
    assert first["dst"]["pj_idx"] == project_color_idx(ids["S"])
    assert first["actor_label"] == "Kurator" and first["source_label"] == "Kurator"
    assert second["actor_label"] == "Human" and second["source_label"] == "MCP"
    assert second["created_at"] == now - timedelta(hours=2)
    assert second["rel"] == "vor 2 Std"


@pytest.mark.asyncio
async def test_non_cross_edges_are_not_listed(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    loose = await seed_node(kind="concept", title="Lose")
    await seed_edge(ids["in_S"], ids["in_A"])                   # child ↔ parent
    await seed_edge(ids["in_A"], loose)                         # orphan end
    other_a = await seed_node(kind="task", title="Noch A")
    await seed_edge(other_a, ids["A"], label="part_of")
    await seed_edge(other_a, ids["in_A"])                       # same project
    async with pool.acquire() as conn:
        assert await cross_project_edges(conn) == []


@pytest.mark.asyncio
async def test_part_of_is_never_a_cross_edge(pool, seed_node, seed_edge):
    """part_of between two non-projects of different projects (a task attached
    to a milestone task) would be cross by sets — part_of is structure,
    not a connection, and stays out."""
    ids = await _projects(seed_node, seed_edge)
    await seed_edge(ids["in_A"], ids["in_B"], label="part_of")
    async with pool.acquire() as conn:
        rows = await cross_project_edges(conn)
    assert rows == []


@pytest.mark.asyncio
async def test_secret_end_is_dropped_and_not_counted(pool, seed_node, seed_edge):
    """A secret end disappears together with its edge — and does not use up the limit
    either (otherwise the number would betray its existence)."""
    ids = await _projects(seed_node, seed_edge)
    sec = await seed_node(kind="Se-cret", title="Schlüssel")
    await seed_edge(sec, ids["B"], label="part_of")
    now = await _db_now(pool)
    real = await seed_edge(ids["in_A"], ids["in_B"])
    hidden_in = await seed_edge(ids["in_A"], sec)
    hidden_out = await seed_edge(sec, ids["in_A"])
    await _set_edge(pool, real, created_at=now - timedelta(hours=3))
    await _set_edge(pool, hidden_in, created_at=now - timedelta(hours=2))
    await _set_edge(pool, hidden_out, created_at=now - timedelta(hours=1))
    async with pool.acquire() as conn:
        one = await cross_project_edges(conn, limit=1)
        every = await cross_project_edges(conn, limit=None)
    assert [r["id"] for r in one] == [real]
    assert [r["id"] for r in every] == [real]
    assert all("Schlüssel" not in (r["src"]["title"], r["dst"]["title"]) for r in every)


@pytest.mark.asyncio
async def test_archived_end_and_revoked_edges_are_dropped(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    gone = await seed_node(kind="task", title="Weg", status="archived")
    await seed_edge(gone, ids["B"], label="part_of")
    await seed_edge(ids["in_A"], gone)
    revoked = await seed_edge(ids["in_A"], ids["in_B"])
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET valid_to = now() WHERE id = $1::uuid", revoked)
        assert await cross_project_edges(conn) == []


@pytest.mark.asyncio
async def test_commit_source_edges_are_excluded(pool, seed_node, seed_edge):
    """Interpretation (plan B5, confirm in the PR-1 review): edges with a commit source
    are missing as in the feed and in the explorer default."""
    ids = await _projects(seed_node, seed_edge)
    commit = await seed_node(kind="commit", title="feat: x")
    await seed_edge(commit, ids["A"], label="part_of")
    await seed_edge(commit, ids["in_B"], label="implements")
    async with pool.acquire() as conn:
        assert await cross_project_edges(conn) == []


@pytest.mark.asyncio
async def test_since_filters_by_edge_creation(pool, seed_node, seed_edge):
    ids = await _projects(seed_node, seed_edge)
    now = await _db_now(pool)
    old = await seed_edge(ids["in_A"], ids["in_B"])
    new = await seed_edge(ids["in_B"], ids["in_A"])
    await _set_edge(pool, old, created_at=now - timedelta(days=3))
    await _set_edge(pool, new, created_at=now - timedelta(hours=1))
    async with pool.acquire() as conn:
        rows = await cross_project_edges(conn, since=now - timedelta(days=1))
    assert [r["id"] for r in rows] == [new]


@pytest.mark.asyncio
async def test_project_filter_uses_project_sets(pool, seed_node, seed_edge):
    """``project_id`` ∈ project sets of one end: an edge from the sub-project
    S also counts for its parent project A."""
    ids = await _projects(seed_node, seed_edge)
    c = await seed_node(kind="project", title="Gamma")
    in_c = await seed_node(kind="task", title="Task C")
    await seed_edge(in_c, c, label="part_of")
    sb = await seed_edge(ids["in_S"], ids["in_B"])
    bc = await seed_edge(ids["in_B"], in_c)
    async with pool.acquire() as conn:
        for_a = await cross_project_edges(conn, project_id=ids["A"])
        for_s = await cross_project_edges(conn, project_id=ids["S"])
        for_b = await cross_project_edges(conn, project_id=ids["B"])
        for_c = await cross_project_edges(conn, project_id=c)
    assert [r["id"] for r in for_a] == [sb]
    assert [r["id"] for r in for_s] == [sb]
    assert {r["id"] for r in for_b} == {sb, bc}
    assert [r["id"] for r in for_c] == [bc]


@pytest.mark.asyncio
async def test_passed_proj_of_is_reused_not_refetched(pool, seed_node, seed_edge,
                                                      monkeypatch):
    ids = await _projects(seed_node, seed_edge)
    ab = await seed_edge(ids["in_A"], ids["in_B"])
    async with pool.acquire() as conn:
        resolved = await resolve_events(conn)

        async def _boom(*_a, **_kw):
            raise AssertionError("proj_of wurde neu geladen")

        monkeypatch.setattr(edge_data, "_project_index", _boom)
        rows = await cross_project_edges(conn, proj_of=resolved.proj_of)
    assert [r["id"] for r in rows] == [ab]
