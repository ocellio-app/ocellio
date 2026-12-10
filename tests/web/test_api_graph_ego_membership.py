"""Review a40, finding 2: the ego mode of /api/graph builds the project assignment
only for the nodes of the response — not over the whole nodes table
(``_project_index``). The B10 expander (a41) calls it per feed row.
The result for these nodes stays the same as in the global path: parent
project one level, multiple membership, archived and secret projects."""
from __future__ import annotations

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import api
from ocellio.web.ego_membership import ego_membership


async def _scene(pool, seed_node, seed_edge) -> dict[str, str]:
    """G ← P ← S (sub-project chain), Q beside it; T in S, X in P and Q, Y in
    an archived and a secret "project"; Z hangs on a task."""
    ids = {
        "G": await seed_node(kind="project", title="Gross"),
        "P": await seed_node(kind="project", title="Parent"),
        "S": await seed_node(kind="project", title="Sub"),
        "Q": await seed_node(kind="project", title="Quer"),
        "R": await seed_node(kind="project", title="Archiv", status="archived"),
        "K": await seed_node(kind="secret", title="Geheim", body="x"),
        "T": await seed_node(kind="task", title="T in S"),
        "X": await seed_node(kind="task", title="X in P und Q"),
        "Y": await seed_node(kind="note", title="Y ohne sichtbares Projekt"),
        "Z": await seed_node(kind="note", title="Z an Task"),
    }
    for src, dst in [("P", "G"), ("S", "P"), ("T", "S"), ("X", "P"), ("X", "Q"),
                     ("Y", "R"), ("Y", "K"), ("Z", "T")]:
        await seed_edge(ids[src], ids[dst], label="part_of")
    for src, dst in [("T", "X"), ("X", "Y"), ("T", "Z")]:
        await seed_edge(ids[src], ids[dst], label="mentions")
    async with pool.acquire() as conn:
        # Q updated last → display project of X (tie-break as in the feed).
        await conn.execute("UPDATE nodes SET updated_at = now() + interval '1 hour' "
                           "WHERE id = $1::uuid", ids["Q"])
    return ids


def _fields(data: dict) -> dict[str, tuple]:
    return {n["id"]: (n["project_id"], n["pj_idx"]) for n in data["nodes"]}


@pytest.mark.asyncio
async def test_ego_does_not_read_the_whole_node_table(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user,
        monkeypatch):
    ids = await _scene(pool, seed_node, seed_edge)
    uid = await seed_user()

    async def _boom(*_a, **_kw):
        raise AssertionError("Ego-Modus hat die ganze nodes-Tabelle gelesen")

    monkeypatch.setattr(api, "_project_index", _boom)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get(f"/api/graph?focus={ids['T']}&depth=1&limit=12")
    assert r.status_code == 200
    assert _fields(r.json())[ids["T"]][0] == ids["S"]


@pytest.mark.asyncio
async def test_ego_project_fields_match_the_global_graph(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    uid = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        full = _fields((await c.get("/api/graph")).json())
        for key in ("T", "X", "S", "P", "Y", "Z"):
            data = (await c.get(f"/api/graph?focus={ids[key]}&depth=2")).json()
            ego = _fields(data)
            assert ego and ego == {nid: full[nid] for nid in ego}, key
            counts: dict[str, int] = {}
            for pid, _idx in ego.values():
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
            assert {p["id"]: p["node_count"] for p in data["meta"]["projects"]} == counts
    assert full[ids["X"]][0] == ids["Q"]
    assert full[ids["Y"]] == (None, None)                       # archived/secret do not count
    assert full[ids["Z"]] == (None, None)                       # part_of onto a task


@pytest.mark.asyncio
async def test_ego_membership_equals_the_global_index_for_its_nodes(
        pool, seed_node, seed_edge):
    """Project sets (cross) and single assignment also agree — the
    expander (a41) marks cross neighbours from it."""
    ids = await _scene(pool, seed_node, seed_edge)
    subset = [ids[k] for k in ("T", "X", "S", "P", "Y", "Z", "Q")]
    async with pool.acquire() as conn:
        full, _visible, _projects = await api._project_index(conn)
        ego = await ego_membership(conn, subset)
    for nid in subset:
        assert ego.projects_of(nid) == full.projects_of(nid), nid
        assert ego.home(nid) == full.home(nid), nid
    assert ego.projects_of(ids["S"]) == {ids["S"], ids["P"], ids["G"]}
    assert ego.is_cross(ids["T"], ids["X"]) is False            # S counts towards P
