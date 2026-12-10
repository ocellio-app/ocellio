from ocellio.core.nodes import create_node
from ocellio.core.edges import create_edge
from ocellio.domain.events import CreateNode, CreateEdge


async def test_context_collapses_to_canonical(pool):
    a = await create_node(pool, CreateNode(title="A", context="acme-labs"),
                          actor="t")
    b = await create_node(pool, CreateNode(title="B", context="ACME Labs"),
                          actor="t")
    assert a["context"] == "acme-labs"
    assert b["context"] == "acme-labs"          # auto-mapped to existing
    assert any(h["kind"] == "auto_mapped" for h in b["hints"])


async def test_new_context_is_hinted(pool):
    a = await create_node(pool, CreateNode(title="A", context="freshctx"),
                          actor="t")
    assert any(h["kind"] == "new_value" and h["field"] == "context"
               for h in a["hints"])


async def test_kind_observed_in_registry(pool):
    await create_node(pool, CreateNode(title="A", kind="concept",
                                       context="dev"), actor="t")
    async with pool.acquire() as conn:
        c = await conn.fetchval(
            "SELECT observed_count FROM schema_registry "
            "WHERE scope='kind' AND name='concept'")
    assert c == 1


async def test_edge_label_canonicalized_and_observed(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                       label="part_of", context="dev"), actor="t")
    e2 = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                            label="Part-Of", context="dev"), actor="t")
    assert e2["label"] == "part_of"            # auto-mapped via canonical key
    async with pool.acquire() as conn:
        c = await conn.fetchval(
            "SELECT observed_count FROM schema_registry "
            "WHERE scope='relation' AND name='part_of'")
    assert c == 2
