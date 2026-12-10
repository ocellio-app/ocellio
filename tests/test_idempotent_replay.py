"""Idempotent replay must resolve the existing projection row via the event's
target_id, not last_event_seq: last_event_seq is non-unique and advances with
every later event on the entity, so a seq-based lookup misses after any
update/archive/invalidate and a retried create would insert a phantom row."""
import pytest
from ocellio.core.nodes import create_node, update_node, archive_node
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.domain.events import CreateNode, UpdateNode, CreateEdge
from ocellio.domain.errors import VersionConflict, InvalidOperation
from ocellio.ops.rebuild import rebuild_projection


async def _counts(pool):
    async with pool.acquire() as conn:
        return (await conn.fetchval("SELECT count(*) FROM nodes"),
                await conn.fetchval("SELECT count(*) FROM edges"),
                await conn.fetchval("SELECT count(*) FROM events"))


async def _snapshot(pool):
    async with pool.acquire() as conn:
        nodes = await conn.fetch(
            "SELECT id, kind, title, body, properties::text, context, status, "
            "merged_into, version FROM nodes ORDER BY id")
        edges = await conn.fetch(
            "SELECT id, src_id, dst_id, label, properties::text, context, "
            "valid_to IS NULL AS active, version FROM edges ORDER BY id")
    return ([dict(r) for r in nodes], [dict(r) for r in edges])


async def test_node_replay_after_update_returns_current_state(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev",
                                           idempotency_key="k-upd"), actor="t")
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1,
                                       title="A2"), actor="t")
    before = await _counts(pool)
    replay = await create_node(pool, CreateNode(title="A", context="dev",
                                                idempotency_key="k-upd"),
                               actor="t")
    after = await _counts(pool)
    assert replay["id"] == n["id"]
    assert replay["title"] == "A2"  # replay returns CURRENT state
    assert replay["version"] == 2
    assert after == before  # no phantom row, no new event


async def test_node_replay_after_archive_returns_original(pool):
    n = await create_node(pool, CreateNode(title="B", context="dev",
                                           idempotency_key="k-arch"), actor="t")
    await archive_node(pool, n["id"], expected_version=1, actor="t")
    before = await _counts(pool)
    replay = await create_node(pool, CreateNode(title="B", context="dev",
                                                idempotency_key="k-arch"),
                               actor="t")
    after = await _counts(pool)
    assert replay["id"] == n["id"]
    assert replay["status"] == "archived"
    assert after == before


async def test_edge_replay_after_invalidate_returns_original(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="rel", context="dev",
                                           idempotency_key="k-edge"), actor="t")
    await invalidate_edge(pool, e["id"], actor="t")
    before = await _counts(pool)
    replay = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                                label="rel", context="dev",
                                                idempotency_key="k-edge"),
                               actor="t")
    after = await _counts(pool)
    assert replay["id"] == e["id"]
    assert replay["valid_to"] is not None  # current state: invalidated
    assert after == before


async def test_rebuild_parity_after_replays(pool):
    n = await create_node(pool, CreateNode(title="N", context="dev",
                                           idempotency_key="k1"), actor="t")
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1,
                                       title="N2"), actor="t")
    await create_node(pool, CreateNode(title="N", context="dev",
                                       idempotency_key="k1"), actor="t")
    m = await create_node(pool, CreateNode(title="M", context="dev",
                                           idempotency_key="k2"), actor="t")
    await archive_node(pool, m["id"], expected_version=1, actor="t")
    await create_node(pool, CreateNode(title="M", context="dev",
                                       idempotency_key="k2"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=n["id"], dst_id=m["id"],
                                           label="rel", context="dev",
                                           idempotency_key="k3"), actor="t")
    await invalidate_edge(pool, e["id"], actor="t")
    await create_edge(pool, CreateEdge(src_id=n["id"], dst_id=m["id"],
                                       label="rel", context="dev",
                                       idempotency_key="k3"), actor="t")
    before = await _snapshot(pool)
    await rebuild_projection(pool)
    after = await _snapshot(pool)
    assert before == after


async def test_node_replay_without_later_events_returns_original(pool):
    n = await create_node(pool, CreateNode(title="X", context="dev",
                                           idempotency_key="k-same"), actor="t")
    replay = await create_node(pool, CreateNode(title="X", context="dev",
                                                idempotency_key="k-same"),
                               actor="t")
    assert replay["id"] == n["id"]
    assert replay["version"] == 1
    assert await _counts(pool) == (1, 0, 1)


async def test_edge_replay_without_later_events_returns_original(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="rel", context="dev",
                                           idempotency_key="k-e1"), actor="t")
    replay = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                                label="rel", context="dev",
                                                idempotency_key="k-e1"),
                               actor="t")
    assert replay["id"] == e["id"]
    assert replay["valid_to"] is None
    assert await _counts(pool) == (2, 1, 3)


async def test_plain_create_without_key_inserts_distinct_rows(pool):
    n1 = await create_node(pool, CreateNode(title="P", context="dev"), actor="t")
    n2 = await create_node(pool, CreateNode(title="P", context="dev"), actor="t")
    assert n1["id"] != n2["id"]
    assert await _counts(pool) == (2, 0, 2)


async def test_update_node_replay_with_same_key_returns_current_state(pool):
    """A retried update_node carrying the SAME idempotency_key must return the
    current node state, NOT raise a spurious VersionConflict. append_event returns
    the original event's seq on the key match; the version-guarded UPDATE would
    then match zero rows (version already advanced) and raise VersionConflict — the
    replay must short-circuit before that. This is exactly the retry workload of the
    LLM-via-MCP data migration (a CF-WAF block or network blip mid-write)."""
    n = await create_node(pool, CreateNode(title="U", context="dev"), actor="t")
    first = await update_node(
        pool, UpdateNode(id=n["id"], expected_version=1, title="U2",
                         idempotency_key="upd-k"), actor="t")
    assert first["version"] == 2 and first["title"] == "U2"
    before = await _counts(pool)
    replay = await update_node(
        pool, UpdateNode(id=n["id"], expected_version=1, title="U2",
                         idempotency_key="upd-k"), actor="t")
    after = await _counts(pool)
    assert replay["id"] == n["id"]
    assert replay["version"] == 2        # NOT bumped again
    assert replay["title"] == "U2"       # current state
    assert after == before               # no new event, no extra version bump


async def test_update_node_without_key_still_raises_on_stale_version(pool):
    """Replay protection is keyed: without an idempotency_key a second update with a
    now-stale expected_version is a genuine conflict and must still raise (the client
    has to re-read). Guards against the replay short-circuit swallowing real conflicts."""
    n = await create_node(pool, CreateNode(title="V", context="dev"), actor="t")
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1, title="V2"),
                      actor="t")
    with pytest.raises(VersionConflict):
        await update_node(pool, UpdateNode(id=n["id"], expected_version=1, title="V3"),
                          actor="t")


async def test_update_node_key_collision_with_other_target_raises(pool):
    """The idempotency index is GLOBAL. An update_node whose key was already spent on
    a DIFFERENT entity must NOT silently return the node unchanged (that would DROP the
    write) — it must raise. The replay short-circuit fires only for a genuine
    node_updated on THIS node."""
    await create_node(pool, CreateNode(title="Other", context="dev",
                                       idempotency_key="dup-key"), actor="t")
    target = await create_node(pool, CreateNode(title="Target", context="dev"),
                               actor="t")
    with pytest.raises(InvalidOperation):
        await update_node(pool, UpdateNode(id=target["id"], expected_version=1,
                                           title="Changed", idempotency_key="dup-key"),
                          actor="t")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT title, version FROM nodes WHERE id=$1",
                                  target["id"])
    assert row["title"] == "Target" and row["version"] == 1   # not silently dropped


async def test_update_node_reusing_create_key_on_same_node_raises(pool):
    """Reusing a node's CREATE key on a later UPDATE of the same node is a collision
    (the key is on a node_created, not a node_updated) — must raise, not silently drop
    the enrichment. The realistic upsert-by-record-key migration footgun."""
    n = await create_node(pool, CreateNode(title="Rec", context="dev",
                                           idempotency_key="rec-42"), actor="t")
    with pytest.raises(InvalidOperation):
        await update_node(pool, UpdateNode(id=n["id"], expected_version=1,
                                           body="enriched", idempotency_key="rec-42"),
                          actor="t")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT body FROM nodes WHERE id=$1", n["id"])
    assert row["body"] is None   # update did NOT silently apply


# prod-audit B3: create_edge / create_node had NO cross-op guard (only
# update_node did), so a key reused across op types phantom-inserted a row
# backed by a foreign-type event that rebuild never replays (live != rebuild)
# and revert cannot invert. They must now raise InvalidOperation instead.


async def test_edge_reusing_a_node_key_raises_and_leaves_no_phantom(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev",
                                           idempotency_key="shared-key"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    before = await _counts(pool)
    with pytest.raises(InvalidOperation):
        await create_edge(pool, CreateEdge(src_id=n["id"], dst_id=b["id"],
                                           label="rel", context="dev",
                                           idempotency_key="shared-key"), actor="t")
    after = await _counts(pool)
    assert after == before   # no phantom edge, no new event


async def test_node_reusing_an_edge_key_raises_and_leaves_no_phantom(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"], label="rel",
                                       context="dev", idempotency_key="edge-key"),
                      actor="t")
    before = await _counts(pool)
    with pytest.raises(InvalidOperation):
        await create_node(pool, CreateNode(title="C", context="dev",
                                           idempotency_key="edge-key"), actor="t")
    after = await _counts(pool)
    assert after == before   # no phantom node, no new event
