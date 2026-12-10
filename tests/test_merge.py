import json
from ocellio.core.nodes import create_node
from ocellio.core.edges import create_edge
from ocellio.core.merge import merge_nodes
from ocellio.domain.events import CreateNode, CreateEdge


async def _n(pool, title, **props):
    return await create_node(
        pool, CreateNode(title=title, context="dev", properties=props),
        actor="t")


async def test_merge_marks_b_merged_into_a(pool):
    a = await _n(pool, "A", color="red")
    b = await _n(pool, "B", shape="round")
    res = await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT * FROM nodes WHERE id=$1", b["id"])
        arow = await conn.fetchrow("SELECT * FROM nodes WHERE id=$1", a["id"])
    assert brow["status"] == "merged"
    assert brow["merged_into"] == a["id"]
    aprops = arow["properties"] if isinstance(arow["properties"], dict) else json.loads(arow["properties"])
    assert aprops["color"] == "red" and aprops["shape"] == "round"
    assert res["version"] == a["version"] + 1


async def test_merge_repoints_b_edges_to_a(pool):
    a = await _n(pool, "A"); b = await _n(pool, "B"); c = await _n(pool, "C")
    await create_edge(pool, CreateEdge(src_id=b["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    async with pool.acquire() as conn:
        active = await conn.fetch(
            "SELECT src_id, dst_id FROM edges WHERE valid_to IS NULL "
            "AND label = 'rel'")
    pairs = {(r["src_id"], r["dst_id"]) for r in active}
    assert (a["id"], c["id"]) in pairs
    assert (b["id"], c["id"]) not in pairs


async def test_merge_dedupes_duplicate_edges(pool):
    a = await _n(pool, "A"); b = await _n(pool, "B"); c = await _n(pool, "C")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=b["id"], dst_id=c["id"],
                                       label="rel", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT count(*) FROM edges WHERE valid_to IS NULL "
            "AND src_id = $1 AND dst_id = $2 AND label = 'rel'",
            a["id"], c["id"])
    assert n == 1


import pytest
from ocellio.domain.errors import InvalidOperation


async def test_self_merge_rejected(pool):
    a = await _n(pool, "A")
    with pytest.raises(InvalidOperation):
        await merge_nodes(pool, into_id=a["id"], from_id=a["id"], actor="t")


async def test_cross_context_merge_rejected(pool):
    from ocellio.core.nodes import create_node
    from ocellio.domain.events import CreateNode
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="musik"), actor="t")
    with pytest.raises(InvalidOperation):
        await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")


async def test_merge_archived_node_rejected(pool):
    from ocellio.core.nodes import create_node, archive_node
    from ocellio.domain.events import CreateNode
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    await archive_node(pool, b["id"], expected_version=1, actor="t")
    with pytest.raises(InvalidOperation):
        await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
