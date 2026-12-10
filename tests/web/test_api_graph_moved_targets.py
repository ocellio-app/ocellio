"""Graph v3 review a47: a row of „Was sich bewegt hat" only points at a node
the graph can draw. The feed keeps the history of archived nodes (an
„archivierte" row, or the creation of a node archived since), but /api/graph
only holds active nodes — a click on such a row re-rooted the ego graph on a
node that is gone and left an empty canvas. Such rows now carry no click
target (node_id None, node_ids [])."""
from __future__ import annotations

from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_rows_point_only_at_active_nodes(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_event, seed_user):
    live = await seed_node(kind="note", title="Bleibt da")
    gone = await seed_node(kind="note", title="Weg damit", status="archived")
    later = await seed_node(kind="task", title="Später archiviert", status="archived")
    link = await seed_edge(gone, live, label="mentions")
    uid = await seed_user()
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
    h = timedelta(hours=1)
    await seed_event(live, actor=uid, created_at=now - 5 * h)
    await seed_event(later, actor=uid, created_at=now - 4 * h)
    await seed_event(link, event_type="edge_created", target="edge", actor=uid,
                     created_at=now - 3 * h)
    await seed_event(gone, event_type="node_archived", actor=uid, created_at=now - 2 * h)
    await seed_event(later, event_type="node_archived", actor=uid, created_at=now - h)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        groups = (await c.get("/api/graph/moved")).json()["groups"]
        graph = (await c.get("/api/graph?timeline=1")).json()
    drawn = {n["id"] for n in graph["nodes"]}
    by_type = {g["type_group"]: g for g in groups}
    assert set(by_type) == {"archived", "linked", "created"}
    # both archived nodes, and the link from one of them: no click target
    for kind in ("archived", "linked"):
        assert (by_type[kind]["node_id"], by_type[kind]["node_ids"]) == (None, []), kind
    # the creations of „Später archiviert" and „Bleibt da" condense into one
    # row (same actor): it selects the node that is still there
    created = by_type["created"]
    assert created["title"] == "Später archiviert" and created["more_n"] == 1
    assert (created["node_id"], created["node_ids"]) == (live, [live])
    # every click target is a node of the graph
    assert live in drawn and all(g["node_id"] in drawn for g in groups if g["node_id"])
