"""S3-D write side: record_co_retrieval — canonical pairs, per-context, top-k, upsert."""
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.retrieval.feedback import record_co_retrieval


async def _n(pool, title, context="dev"):
    return await create_node(pool, CreateNode(title=title, context=context), actor="t")


async def _rows(pool):
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT a_id, b_id, context, count FROM co_retrieval ORDER BY count DESC")


async def test_records_canonical_pair_count_one(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    # feed in NON-canonical order — stored pair must be a_id < b_id regardless
    await record_co_retrieval(pool, [(b["id"], "dev"), (a["id"], "dev")])
    rows = await _rows(pool)
    assert len(rows) == 1
    assert str(rows[0]["a_id"]) < str(rows[0]["b_id"])   # canonical
    assert rows[0]["count"] == 1 and rows[0]["context"] == "dev"


async def test_repeat_increments_count(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    pairs = [(a["id"], "dev"), (b["id"], "dev")]
    await record_co_retrieval(pool, pairs)
    await record_co_retrieval(pool, pairs)
    await record_co_retrieval(pool, pairs)
    rows = await _rows(pool)
    assert len(rows) == 1 and rows[0]["count"] == 3   # upsert, not new rows


async def test_only_pairs_within_same_context(pool):
    a = await _n(pool, "A", context="dev")
    b = await _n(pool, "B", context="ops")
    # different contexts → edges are context-scoped → no cross-context pair
    await record_co_retrieval(pool, [(a["id"], "dev"), (b["id"], "ops")])
    assert await _rows(pool) == []


async def test_top_k_caps_pairs(pool):
    ns = [await _n(pool, f"N{i}") for i in range(4)]
    hits = [(n["id"], "dev") for n in ns]
    await record_co_retrieval(pool, hits, top_k=3)   # only first 3 → C(3,2)=3 pairs
    assert len(await _rows(pool)) == 3


async def test_fewer_than_two_hits_records_nothing(pool):
    a = await _n(pool, "A")
    await record_co_retrieval(pool, [(a["id"], "dev")])
    assert await _rows(pool) == []


async def test_duplicate_id_in_context_makes_no_self_pair(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    # same id twice (e.g. defensive caller) must never produce an a==b row (CHECK a<b)
    await record_co_retrieval(pool, [(a["id"], "dev"), (a["id"], "dev"), (b["id"], "dev")])
    rows = await _rows(pool)
    assert len(rows) == 1
    assert str(rows[0]["a_id"]) != str(rows[0]["b_id"])
