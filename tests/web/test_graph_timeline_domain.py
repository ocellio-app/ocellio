"""Graph v3 time travel (Plan B7, review a47) over the real domain paths —
not only ``UPDATE edges SET valid_to``: an edge invalidated and reactivated
by revert, an edge whose creation was reverted, and the edges a merge ends or
re-points. Pins the known limit of Plan B7 on purpose: a reactivated edge
carries valid_to NULL again and shows on every stage after its start (the
as_of way has the same limit, temporal.edges_active_clause)."""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.domain.events import CreateEdge


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


async def _link(pool, src: str, dst: str, label: str = "mentions") -> str:
    edge = await create_edge(pool, CreateEdge(src_id=UUID(src), dst_id=UUID(dst),
                                              label=label, context="dev"), "a1")
    return str(edge["id"])


async def _event(pool, edge_id: str, event_type: str):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM events WHERE target_id = $1::uuid AND event_type = $2",
            edge_id, event_type)


async def _backdate(pool, edge_id: str, days: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET created_at = now() - make_interval(days => $2), "
                           "valid_from = now() - make_interval(days => $2) WHERE id = $1::uuid",
                           edge_id, days)


async def _graphs(client_factory, mint_session, seed_user, *urls) -> list[dict]:
    uid = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        return [(await c.get(url)).json() for url in urls]


def _on_stage(data: dict, edge: dict, k: int) -> bool:
    stages = data["meta"]["timeline"]["stages"]
    if k == len(stages) - 1:
        return not edge["valid_to"]
    at = _t(stages[k]["at"])
    return _t(edge["valid_from"]) < at and (not edge["valid_to"] or _t(edge["valid_to"]) >= at)


@pytest.mark.asyncio
async def test_invalidated_then_reactivated_edge_runs_through(
        client_factory, pool, mint_session, seed_node, seed_user):
    a, b = await seed_node(title="Anker"), await seed_node(title="Brücke")
    eid = await _link(pool, a, b)
    await _backdate(pool, eid, 10)
    await invalidate_edge(pool, UUID(eid), "a1")
    await revert_event(pool, await _event(pool, eid, "edge_invalidated"), "a1")
    (data,) = await _graphs(client_factory, mint_session, seed_user, "/api/graph?timeline=1")
    edge = next(e for e in data["edges"] if e["id"] == eid)
    # known limit (Plan B7): the gap is gone, the edge runs on every stage
    # after its start and on "now"
    assert edge["valid_to"] is None
    stages = data["meta"]["timeline"]["stages"]
    started = [_t(s["at"]) > _t(edge["valid_from"]) for s in stages[:-1]] + [True]
    assert [_on_stage(data, edge, k) for k in range(14)] == started
    assert started.index(True) <= 4 and all(started[started.index(True):])


@pytest.mark.asyncio
async def test_reverted_creation_is_an_ended_edge(
        client_factory, pool, mint_session, seed_node, seed_user):
    a, b = await seed_node(title="Anker"), await seed_node(title="Brücke")
    eid = await _link(pool, a, b)
    await _backdate(pool, eid, 3)
    await revert_event(pool, await _event(pool, eid, "edge_created"), "a1")
    now, tl = await _graphs(client_factory, mint_session, seed_user,
                            "/api/graph", "/api/graph?timeline=1")
    assert eid not in {e["id"] for e in now["edges"]}
    edge = next(e for e in tl["edges"] if e["id"] == eid)
    assert edge["valid_to"] is not None and _t(edge["valid_to"]) >= _t(edge["valid_from"])
    assert _on_stage(tl, edge, 12) and not _on_stage(tl, edge, 13)
    assert tl["meta"]["total_edges"] == now["meta"]["total_edges"]


@pytest.mark.asyncio
async def test_merge_drops_the_tombstone_edge_and_repoints_the_other(
        client_factory, pool, mint_session, seed_node, seed_user):
    a, b = await seed_node(title="Bleibt"), await seed_node(title="Geht auf")
    x, y = await seed_node(title="Ziel X"), await seed_node(title="Ziel Y")
    await _link(pool, a, x)
    dup = await _link(pool, b, x)                     # same signature as a→x after the merge
    moved = await _link(pool, b, y, label="relates_to")
    await merge_nodes(pool, UUID(a), UUID(b), actor="a1", source="agent")
    tl, ego = await _graphs(client_factory, mint_session, seed_user,
                            "/api/graph?timeline=1", f"/api/graph?timeline=1&focus={a}&depth=2")
    for data in (tl, ego):
        assert b not in {n["id"] for n in data["nodes"]}              # tombstone: status merged
        edges = {e["id"]: e for e in data["edges"]}
        assert dup not in edges                  # ended at the merge, its end is the tombstone
        assert (edges[moved]["source"], edges[moved]["target"], edges[moved]["valid_to"]) == (
            a, y, None)                          # re-pointed onto the survivor, running
