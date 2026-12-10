from ocellio.core.nodes import create_node
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.domain.events import CreateNode, CreateEdge


async def _two_nodes(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    return a["id"], b["id"]


async def test_create_edge_is_active(pool):
    a, b = await _two_nodes(pool)
    e = await create_edge(pool, CreateEdge(src_id=a, dst_id=b, label="part_of",
                                           context="dev"), actor="t")
    assert e["label"] == "part_of"
    assert e["valid_to"] is None


async def test_invalidate_edge_sets_valid_to(pool):
    a, b = await _two_nodes(pool)
    e = await create_edge(pool, CreateEdge(src_id=a, dst_id=b, label="x",
                                           context="dev"), actor="t")
    inv = await invalidate_edge(pool, e["id"], actor="t")
    assert inv["valid_to"] is not None


async def test_create_edge_writes_event(pool):
    a, b = await _two_nodes(pool)
    e = await create_edge(pool, CreateEdge(src_id=a, dst_id=b, label="x",
                                           context="dev"), actor="t")
    async with pool.acquire() as conn:
        ev = await conn.fetchrow(
            "SELECT event_type FROM events WHERE target_id = $1", e["id"])
    assert ev["event_type"] == "edge_created"


import pytest
from ocellio.domain.errors import NotFound
from ocellio.domain.ids import new_id


async def test_create_edge_missing_node_raises_notfound(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    with pytest.raises(NotFound):
        await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=new_id(),
                                           label="x", context="dev"), actor="t")
