"""B4: a projection rebuild must preserve the ORIGINAL temporal columns
(edges.valid_from/valid_to, nodes.created_at/updated_at) instead of flattening
them to the rebuild instant. Flattening broke every historical as_of query
after a rebuild — the DR tool destroyed the very invariant it exists to protect.
"""
from datetime import timedelta

from ocellio.core.nodes import create_node, update_node, archive_node
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.domain.events import CreateNode, UpdateNode, CreateEdge
from ocellio.ops.rebuild import rebuild_projection
from ocellio.temporal import edges_active_clause


async def _event_id(pool, target_id, event_type):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM events WHERE target_id = $1 AND event_type = $2 "
            "ORDER BY seq DESC LIMIT 1", target_id, event_type)


async def _temporal(pool):
    """Full temporal snapshot: the columns a rebuild used to flatten to now()."""
    async with pool.acquire() as conn:
        nodes = await conn.fetch(
            "SELECT id, status, merged_into, created_at, updated_at "
            "FROM nodes ORDER BY id")
        edges = await conn.fetch(
            "SELECT id, src_id, dst_id, valid_from, valid_to "
            "FROM edges ORDER BY id")
    return ([dict(r) for r in nodes], [dict(r) for r in edges])


async def test_rebuild_preserves_edge_and_node_timestamps(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    c = await create_node(pool, CreateNode(title="C", context="dev"), actor="t")
    e1 = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                            label="rel", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await invalidate_edge(pool, e1["id"], actor="t")
    await update_node(pool, UpdateNode(id=c["id"], expected_version=1, title="C2"),
                      actor="t")
    await archive_node(pool, b["id"], expected_version=1, actor="t")

    before = await _temporal(pool)
    await rebuild_projection(pool)
    after = await _temporal(pool)
    assert before == after


async def test_rebuild_preserves_merge_timestamps(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    c = await create_node(pool, CreateNode(title="C", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=b["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")

    before = await _temporal(pool)
    await rebuild_projection(pool)
    after = await _temporal(pool)
    assert before == after


async def test_rebuild_preserves_revert_timestamps(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="rel", context="dev"), actor="t")
    ev = await _event_id(pool, e["id"], "edge_created")
    await revert_event(pool, ev, actor="t")   # inverse sets valid_to (now() live)

    before = await _temporal(pool)
    await rebuild_projection(pool)
    after = await _temporal(pool)
    assert before == after


async def test_as_of_query_survives_rebuild(pool):
    """Functional invariant: an as_of edge query returns the SAME result before
    and after a rebuild. The flattening bug made valid_from = rebuild-time, so a
    query for a moment shortly after the real creation wrongly returned 0 edges."""
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="rel", context="dev"), actor="t")
    async with pool.acquire() as conn:
        vf = await conn.fetchval("SELECT valid_from FROM edges WHERE id=$1", e["id"])

    after_creation = vf + timedelta(seconds=1)
    before_creation = vf - timedelta(seconds=1)

    async def active_at(ts):
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT count(*) FROM edges e WHERE {edges_active_clause('$1')}", ts)

    live_after = await active_at(after_creation)
    live_before = await active_at(before_creation)
    await rebuild_projection(pool)
    rebuilt_after = await active_at(after_creation)
    rebuilt_before = await active_at(before_creation)

    assert live_after == rebuilt_after == 1     # active just after creation, both sides
    assert live_before == rebuilt_before == 0   # not yet active just before creation
