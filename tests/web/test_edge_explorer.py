"""Puls v3 B6 (a43): edge_explorer — the edges of a project for the
edge explorer of the project page (spec §5.4).

Candidates from the edges table: active edges (both ends active) and those ended in the
last 90 days, with at least one end in the project (project set
per ADR N5, sub-project counts towards the parent project). Without part_of onto projects
(membership, sits in "Content by kind"), without edges with a commit source
(by default), direction as stored.
Filters alle | cross | neu | curator; ended edges only under "All".
Secret ends: neither listed nor counted.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

import pytest

from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.domain.events import CreateEdge
from ocellio.web.edge_data import cross_project_edges, edge_explorer
from ocellio.web.pulse_data import project_color_idx


async def _scene(seed_node, seed_edge) -> dict[str, str]:
    """Alpha (P) with two tasks, Beta (Q) with one, Sub (S) under Alpha."""
    ids = {"P": await seed_node(kind="project", title="Alpha"),
           "Q": await seed_node(kind="project", title="Beta"),
           "S": await seed_node(kind="project", title="Sub")}
    await seed_edge(ids["S"], ids["P"], label="part_of")
    for key, proj in (("p1", "P"), ("p2", "P"), ("q1", "Q"), ("s1", "S")):
        ids[key] = await seed_node(kind="task", title=f"Task {key}")
        await seed_edge(ids[key], ids[proj], label="part_of")
    return ids


async def _set(pool, eid: str, **cols) -> None:
    sets = ", ".join(f"{k} = ${i}" for i, k in enumerate(cols, start=2))
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE edges SET {sets} WHERE id = $1::uuid", eid,
                           *cols.values())


async def _now(pool) -> datetime:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT now()")


async def _explore(pool, pid, **kw):
    async with pool.acquire() as conn:
        return await edge_explorer(conn, pid, **kw)


@pytest.mark.asyncio
async def test_lists_member_edges_in_stored_direction(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    inner = await seed_edge(ids["p1"], ids["p2"], label="blocks")
    incoming = await seed_edge(ids["q1"], ids["p1"], label="mentions")
    await seed_edge(ids["q1"], ids["Q"], label="depends_on")     # Beta only
    now = await _now(pool)
    await _set(pool, inner, created_at=now - timedelta(hours=2))
    await _set(pool, incoming, created_at=now - timedelta(hours=1))
    res = await _explore(pool, ids["P"])
    assert [r["id"] for r in res["rows"]] == [incoming, inner]   # newest first
    row = res["rows"][0]
    # Stored direction: the project member sits at the dst end, the row
    # stays q1 → p1 with the raw label (no invented inverse labels).
    assert (row["src"]["id"], row["label"], row["dst"]["id"]) == (
        ids["q1"], "mentions", ids["p1"])
    assert row["src"]["title"] == "Task q1" and row["src"]["kind"] == "task"
    assert row["cross"] is True and row["cross_side"] == "src"
    assert row["cross_project"] == {"id": ids["Q"], "title": "Beta",
                                    "pj_idx": project_color_idx(ids["Q"])}
    assert res["rows"][1]["cross"] is False and res["rows"][1]["cross_project"] is None
    assert res["total"] == 2


@pytest.mark.asyncio
async def test_membership_part_of_is_not_listed(pool, seed_node, seed_edge):
    """part_of onto the project itself is missing (spec §5.4) — likewise onto a sub-
    project or another project: membership is structure, not a
    connection. part_of between two non-projects stays."""
    ids = await _scene(seed_node, seed_edge)
    await seed_edge(ids["p1"], ids["Q"], label="part_of")         # also in Beta
    inner = await seed_edge(ids["p2"], ids["p1"], label="part_of")
    res = await _explore(pool, ids["P"])
    assert [r["id"] for r in res["rows"]] == [inner]
    assert res["total"] == 1


@pytest.mark.asyncio
async def test_subproject_members_belong_to_the_parent(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    e = await seed_edge(ids["s1"], ids["q1"], label="mentions")
    res = await _explore(pool, ids["P"], mode="cross")
    assert [r["id"] for r in res["rows"]] == [e]
    assert (await _explore(pool, ids["S"], mode="cross"))["total"] == 1


@pytest.mark.asyncio
async def test_commit_edges_are_off_by_default(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    commit = await seed_node(kind="commit", title="feat: x")
    await seed_edge(commit, ids["P"], label="part_of")
    implements = await seed_edge(commit, ids["p1"], label="implements")
    res = await _explore(pool, ids["P"])
    assert implements not in {r["id"] for r in res["rows"]}
    with_commits = await _explore(pool, ids["P"], with_commits=True)
    assert implements in {r["id"] for r in with_commits["rows"]}


@pytest.mark.asyncio
async def test_secret_end_is_neither_listed_nor_counted(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    secret = await seed_node(kind="Se-cret", title="Signing Key")
    await seed_edge(secret, ids["P"], label="part_of")
    await seed_edge(ids["p1"], secret, label="depends_on")
    await seed_edge(secret, ids["q1"], label="mentions")
    visible = await seed_edge(ids["p1"], ids["q1"], label="mentions")
    res = await _explore(pool, ids["P"])
    assert [r["id"] for r in res["rows"]] == [visible]
    assert "Signing Key" not in repr(res) and secret not in repr(res)
    assert res["counts"] == {"alle": 1, "cross": 1, "neu": 1, "curator": 0}


@pytest.mark.asyncio
async def test_active_edge_to_an_archived_node_is_not_listed(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    old = await seed_node(kind="note", title="Archiviert", status="archived")
    await seed_edge(ids["p1"], old, label="mentions")
    res = await _explore(pool, ids["P"])
    assert all(r["dst"]["id"] != old for r in res["rows"])


@pytest.mark.asyncio
async def test_modes_filter_and_count(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    now = await _now(pool)
    old_inner = await seed_edge(ids["p1"], ids["p2"], label="blocks")
    new_cross = await seed_edge(ids["p1"], ids["q1"], label="mentions")
    curator = await seed_edge(ids["p2"], ids["q1"], label="mentions")
    await _set(pool, old_inner, created_at=now - timedelta(days=20))
    await _set(pool, new_cross, created_at=now - timedelta(hours=3))
    await _set(pool, curator, created_at=now - timedelta(days=2), source="curator")
    marker = now - timedelta(days=1)

    def ids_of(res):
        return [r["id"] for r in res["rows"]]

    alle = await _explore(pool, ids["P"], since=marker)
    assert ids_of(alle) == [new_cross, curator, old_inner]
    assert ids_of(await _explore(pool, ids["P"], mode="cross", since=marker)) == [
        new_cross, curator]
    neu = await _explore(pool, ids["P"], mode="neu", since=marker)
    assert ids_of(neu) == [new_cross]
    assert [r["is_new"] for r in alle["rows"] if r["id"] == new_cross] == [True]
    assert ids_of(await _explore(pool, ids["P"], mode="curator", since=marker)) == [curator]
    assert alle["counts"] == {"alle": 3, "cross": 2, "neu": 1, "curator": 1}
    # Without a marker (or older than 14 days) "new" is the 14-day window as in the pulse.
    no_marker = await _explore(pool, ids["P"], mode="neu")
    assert set(ids_of(no_marker)) == {new_cross, curator}


@pytest.mark.asyncio
async def test_unknown_mode_falls_back_to_alle(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    res = await _explore(pool, ids["P"], mode="quatsch")
    assert res["mode"] == "alle" and res["total"] == res["counts"]["alle"]


@pytest.mark.asyncio
async def test_cross_mode_is_the_b5_source(pool, seed_node, seed_edge):
    """Explorer filter cross and project stat 2 have one source (spec §5.1):
    the same edges as cross_project_edges(project_id=…)."""
    ids = await _scene(seed_node, seed_edge)
    await seed_edge(ids["p1"], ids["q1"], label="mentions")
    await seed_edge(ids["q1"], ids["s1"], label="depends_on")
    await seed_edge(ids["p1"], ids["p2"], label="blocks")
    commit = await seed_node(kind="commit", title="fix: y")
    await seed_edge(commit, ids["Q"], label="part_of")
    await seed_edge(commit, ids["p1"], label="implements")      # commit source: out
    res = await _explore(pool, ids["P"], mode="cross")
    async with pool.acquire() as conn:
        b5 = await cross_project_edges(conn, project_id=ids["P"], limit=None)
    assert [r["id"] for r in res["rows"]] == [e["id"] for e in b5]
    assert res["counts"]["cross"] == len(b5) == 2


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_ended_edges_only_under_alle_and_within_90_days(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    edge = await create_edge(pool, CreateEdge(src_id=UUID(ids["p1"]), dst_id=UUID(ids["q1"]),
                                              label="mentions", context="dev"), "a1")
    await invalidate_edge(pool, edge["id"], "a1")
    ancient = await seed_edge(ids["p2"], ids["q1"], label="mentions")
    now = await _now(pool)
    await _set(pool, ancient, valid_to=now - timedelta(days=91))
    res = await _explore(pool, ids["P"])
    rows = {r["id"]: r for r in res["rows"]}
    assert str(edge["id"]) in rows and ancient not in rows
    row = rows[str(edge["id"])]
    assert row["is_invalid"] is True and row["valid_label"].endswith("(widerrufen)")
    for mode in ("cross", "neu", "curator"):
        assert (await _explore(pool, ids["P"], mode=mode))["total"] == 0
    assert res["counts"]["alle"] == 1                # only the revoked one


@pytest.mark.asyncio
async def test_pagination_and_total(pool, seed_node, seed_edge):
    ids = await _scene(seed_node, seed_edge)
    now = await _now(pool)
    made = []
    for i in range(54):
        n = await seed_node(kind="note", title=f"Notiz {i:02d}")
        e = await seed_edge(ids["p1"], n, label="mentions")
        await _set(pool, e, created_at=now - timedelta(minutes=i))
        made.append(e)
    first = await _explore(pool, ids["P"])
    assert len(first["rows"]) == 50 and first["total"] == 54
    assert [r["id"] for r in first["rows"]] == made[:50]
    rest = await _explore(pool, ids["P"], offset=50)
    assert [r["id"] for r in rest["rows"]] == made[50:]
    assert rest["total"] == 54
