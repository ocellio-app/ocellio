from ocellio.core.nodes import create_node, update_node, archive_node
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.domain.events import CreateNode, UpdateNode, CreateEdge
from ocellio.ops.rebuild import rebuild_projection


async def _snapshot(pool):
    async with pool.acquire() as conn:
        nodes = await conn.fetch(
            "SELECT id, kind, title, body, properties::text, context, status, "
            "merged_into, version FROM nodes ORDER BY id")
        edges = await conn.fetch(
            "SELECT id, src_id, dst_id, label, properties::text, context, "
            "valid_to IS NULL AS active, version FROM edges ORDER BY id")
    return ([dict(r) for r in nodes], [dict(r) for r in edges])


async def test_rebuild_equals_incremental(pool):
    a = await create_node(pool, CreateNode(title="A", kind="concept",
                                           context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    c = await create_node(pool, CreateNode(title="C", context="dev"), actor="t")
    await update_node(pool, UpdateNode(id=a["id"], expected_version=1,
                                       title="A2"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=c["id"],
                                           label="rel", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=b["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    await invalidate_edge(pool, e["id"], actor="t")

    before = await _snapshot(pool)
    await rebuild_projection(pool)
    after = await _snapshot(pool)
    assert before == after


async def test_rebuild_after_revert(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await update_node(pool, UpdateNode(id=a["id"], expected_version=1,
                                       title="B"), actor="t")
    async with pool.acquire() as conn:
        ev = await conn.fetchval(
            "SELECT id FROM events WHERE target_id=$1 AND event_type='node_updated' "
            "ORDER BY seq DESC LIMIT 1", a["id"])
    await revert_event(pool, ev, actor="t")
    before = await _snapshot(pool)
    await rebuild_projection(pool)
    after = await _snapshot(pool)
    assert before == after
