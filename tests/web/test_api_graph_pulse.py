"""Puls v3 B7 (a40): /api/graph additively delivers the node fields project_id,
pj_idx, created_at, is_new, quiet and meta.projects/meta.since — globally and
in ego mode. Contract snapshot: the v1 fields keep shape and values.
"New" only reads the visit marker (read_pulse_seen), the secret guardrail
stays unchanged."""
from __future__ import annotations

from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.pulse_data import project_color_idx

OLD_NODE = {"id", "title", "kind", "context", "edge_count", "is_orphan"}
NEW_NODE = {"project_id", "pj_idx", "created_at", "is_new", "quiet",
            "created_label"}                                   # created_label: a47
OLD_META = {"total_entities", "total_edges", "orphan_count", "context",
            "dropped_edges", "focus", "depth", "truncated", "as_of"}


async def _scene(pool, seed_node, seed_edge, seed_user) -> dict[str, str]:
    """Project Alpha with two tasks, one loose note, a secret in the project.
    Timestamps fixed relative to now(): order and "new" deterministic."""
    ids = {
        "P": await seed_node(kind="project", title="Alpha"),
        "T1": await seed_node(kind="task", title="Eins"),
        "T2": await seed_node(kind="task", title="Zwei"),
        "L": await seed_node(kind="note", title="Lose"),
        "S": await seed_node(kind="secret", title="Schlüssel", body="x"),
    }
    await seed_edge(ids["T1"], ids["P"], label="part_of")
    await seed_edge(ids["T2"], ids["P"], label="part_of")
    await seed_edge(ids["S"], ids["P"], label="part_of")
    await seed_edge(ids["T1"], ids["T2"], label="mentions")
    await seed_edge(ids["T1"], ids["S"], label="mentions")
    h, d = timedelta(hours=1), timedelta(days=1)
    times = {"P": (40 * d, h), "T1": (2 * h, 2 * h), "T2": (3 * d, 3 * h),
             "L": (30 * d, 20 * d), "S": (h, 5 * h)}
    async with pool.acquire() as conn:
        for key, (created, updated) in times.items():
            await conn.execute(
                "UPDATE nodes SET created_at = now() - $2::interval, "
                "updated_at = now() - $3::interval WHERE id = $1::uuid",
                ids[key], created, updated)
    ids["uid"] = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET pulse_seen_prev = now() - interval '1 day' "
            "WHERE id = $1::uuid", ids["uid"])
    return ids


@pytest.mark.asyncio
async def test_v1_contract_snapshot_is_unchanged(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        data = (await c.get("/api/graph")).json()
    assert [{k: n[k] for k in OLD_NODE} for n in data["nodes"]] == [
        {"id": ids["P"], "title": "Alpha", "kind": "project", "context": "dev",
         "edge_count": 2, "is_orphan": False},
        {"id": ids["T1"], "title": "Eins", "kind": "task", "context": "dev",
         "edge_count": 2, "is_orphan": False},
        {"id": ids["T2"], "title": "Zwei", "kind": "task", "context": "dev",
         "edge_count": 2, "is_orphan": False},
        {"id": ids["L"], "title": "Lose", "kind": "note", "context": "dev",
         "edge_count": 0, "is_orphan": True},
    ]
    assert all(set(n) == OLD_NODE | NEW_NODE for n in data["nodes"])
    assert sorted((e["source"], e["target"], e["relation"]) for e in data["edges"]) == sorted([
        (ids["T1"], ids["P"], "part_of"), (ids["T2"], ids["P"], "part_of"),
        (ids["T1"], ids["T2"], "mentions")])
    # v1 edge fields plus the additive B7 edge fields (a47, test_api_graph_edges.py)
    assert all(set(e) == {"id", "source", "target", "relation", "created_at", "is_new",
                          "cross", "valid_from", "valid_to"} for e in data["edges"])
    assert {k: data["meta"][k] for k in OLD_META} == {
        "total_entities": 4, "total_edges": 3, "orphan_count": 1, "context": None,
        "dropped_edges": 2, "focus": None, "depth": None, "truncated": False,
        "as_of": None}
    assert set(data["meta"]) == OLD_META | {"projects", "since", "as_of_label", "timeline"}


@pytest.mark.asyncio
async def test_new_node_fields_and_meta(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        data = (await c.get("/api/graph")).json()
    by_id = {n["id"]: n for n in data["nodes"]}
    assert by_id[ids["T1"]]["project_id"] == ids["P"]
    assert by_id[ids["P"]]["project_id"] == ids["P"]
    assert by_id[ids["L"]]["project_id"] is None and by_id[ids["L"]]["pj_idx"] is None
    assert by_id[ids["T2"]]["pj_idx"] == project_color_idx(ids["P"])
    assert {k for k, n in by_id.items() if n["is_new"]} == {ids["T1"]}   # marker: 1 day ago
    assert {k for k, n in by_id.items() if n["quiet"]} == {ids["L"]}
    assert by_id[ids["T1"]]["created_at"].endswith("+00:00")
    # Secret counts nowhere — not even as a project member.
    assert data["meta"]["projects"] == [
        {"id": ids["P"], "title": "Alpha", "pj_idx": project_color_idx(ids["P"]),
         "has_new": True, "node_count": 3}]
    assert data["meta"]["since"] is not None


@pytest.mark.asyncio
async def test_without_marker_new_means_last_fourteen_days(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_prev = now() - interval '30 days' "
                           "WHERE id = $1::uuid", ids["uid"])
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        data = (await c.get("/api/graph")).json()
    assert data["meta"]["since"] is None
    assert {n["id"] for n in data["nodes"] if n["is_new"]} == {ids["T1"], ids["T2"]}


@pytest.mark.asyncio
async def test_ego_mode_carries_the_same_fields(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        data = (await c.get(f"/api/graph?focus={ids['T1']}&depth=1")).json()
    by_id = {n["id"]: n for n in data["nodes"]}
    assert set(by_id) == {ids["T1"], ids["P"], ids["T2"]}                # never the secret
    # Ego mode additionally cross_to_focus (Review a41, test_api_graph_ego_cross.py).
    assert all(set(n) == OLD_NODE | NEW_NODE | {"cross_to_focus"} for n in data["nodes"])
    assert by_id[ids["T1"]]["is_new"] is True
    assert by_id[ids["T2"]]["project_id"] == ids["P"]
    assert data["meta"]["focus"] == ids["T1"] and data["meta"]["depth"] == 1
    assert data["meta"]["projects"][0]["node_count"] == 3


@pytest.mark.asyncio
async def test_missing_focus_still_answers_with_the_new_meta(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        data = (await c.get(f"/api/graph?focus={ids['S']}")).json()   # secret focus
    assert data["nodes"] == [] and data["edges"] == []
    assert data["meta"]["projects"] == []


@pytest.mark.asyncio
async def test_as_of_keeps_nodes_current_but_fields_present(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge, seed_user)
    async with pool.acquire() as conn:
        as_of = (await conn.fetchval("SELECT now()") - timedelta(minutes=1)).isoformat()
    async with client_factory({COOKIE_NAME: await mint_session(ids["uid"])}) as c:
        r = await c.get("/api/graph", params={"as_of": as_of})
    data = r.json()
    assert r.status_code == 200
    assert all(set(n) == OLD_NODE | NEW_NODE for n in data["nodes"])
