import json
import pytest
from ocellio.core.nodes import create_node, update_node, archive_node
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.domain.events import CreateNode, UpdateNode, CreateEdge
from ocellio.domain.errors import InvalidOperation


async def _event_id(pool, target_id, event_type):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM events WHERE target_id = $1 AND event_type = $2 "
            "ORDER BY seq DESC LIMIT 1", target_id, event_type)


async def test_revert_node_created_archives(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    ev = await _event_id(pool, n["id"], "node_created")
    await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", n["id"])
    assert row["status"] == "archived"


async def test_revert_node_updated_restores_preimage(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1,
                                       title="B"), actor="t")
    ev = await _event_id(pool, n["id"], "node_updated")
    await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT title FROM nodes WHERE id=$1", n["id"])
    assert row["title"] == "A"


async def test_revert_edge_created_invalidates(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                           label="x", context="dev"), actor="t")
    ev = await _event_id(pool, e["id"], "edge_created")
    await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT valid_to FROM edges WHERE id=$1",
                                  e["id"])
    assert row["valid_to"] is not None


async def test_revert_merge_restores_b(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    ev = await _event_id(pool, a["id"], "node_merged")
    await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes "
                                   "WHERE id=$1", b["id"])
    assert brow["status"] == "active"
    assert brow["merged_into"] is None


async def test_revert_appends_revert_event(pool):
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    ev = await _event_id(pool, n["id"], "node_created")
    await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        rv = await conn.fetchrow(
            "SELECT caused_by FROM events WHERE event_type = 'revert'")
    assert rv["caused_by"] == ev


async def test_double_revert_rejected(pool):
    from ocellio.domain.errors import InvalidOperation
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    ev = await _event_id(pool, n["id"], "node_created")
    await revert_event(pool, ev, actor="t")
    with pytest.raises(InvalidOperation):
        await revert_event(pool, ev, actor="t")


async def test_revert_non_latest_event_rejected(pool):
    from ocellio.domain.errors import InvalidOperation
    n = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1,
                                       title="B"), actor="t")
    upd_ev = await _event_id(pool, n["id"], "node_updated")
    # a later event supersedes the update → reverting the update is now stale
    await archive_node(pool, n["id"], expected_version=2, actor="t")
    with pytest.raises(InvalidOperation):
        await revert_event(pool, upd_ev, actor="t")


async def test_revert_merge_rejected_when_migrated_edge_changed(pool):
    # M4: reverting node_merged must NOT clobber an intervening change to a
    # migrated edge. GUARD 2 locks only the surviving target "a"; here an edge
    # re-pointed b→a by the merge is invalidated afterwards, advancing its
    # last_event_seq past the merge seq, so the merge-aware guard must refuse.
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    c = await create_node(pool, CreateNode(title="C", context="dev"), actor="t")
    e = await create_edge(pool, CreateEdge(src_id=b["id"], dst_id=c["id"],
                                           label="x", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    ev = await _event_id(pool, a["id"], "node_merged")
    # intervening change: invalidate the migrated edge (advances its seq)
    await invalidate_edge(pool, e["id"], actor="t")
    async with pool.acquire() as conn:
        before = await conn.fetchrow(
            "SELECT src_id, valid_to, last_event_seq FROM edges WHERE id=$1",
            e["id"])
    with pytest.raises(InvalidOperation):
        await revert_event(pool, ev, actor="t")
    # the failed revert clobbered nothing: edge + merged-away node untouched
    async with pool.acquire() as conn:
        after = await conn.fetchrow(
            "SELECT src_id, valid_to, last_event_seq FROM edges WHERE id=$1",
            e["id"])
        brow = await conn.fetchrow(
            "SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert after["src_id"] == before["src_id"] == a["id"]
    assert after["valid_to"] is not None            # still invalidated
    assert after["last_event_seq"] == before["last_event_seq"]
    assert brow["status"] == "merged"               # b NOT revived
    assert brow["merged_into"] == a["id"]


async def test_revert_merge_rejected_when_merged_away_node_changed(pool):
    # M4: reverting node_merged must NOT clobber an intervening edit to the
    # merged-away node "b". GUARD 2 checks only "a", so without the merge-aware
    # guard the revive-b inverse would silently overwrite b's edit.
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    await merge_nodes(pool, into_id=a["id"], from_id=b["id"], actor="t")
    ev = await _event_id(pool, a["id"], "node_merged")
    # b's version is 2 after the merge; edit it (advances b.last_event_seq)
    await update_node(pool, UpdateNode(id=b["id"], expected_version=2,
                                       title="B-edited"), actor="t")
    with pytest.raises(InvalidOperation):
        await revert_event(pool, ev, actor="t")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow(
            "SELECT title, status, merged_into FROM nodes WHERE id=$1", b["id"])
    # the intervening edit survived; b was not revived by the failed revert
    assert brow["title"] == "B-edited"
    assert brow["status"] == "merged"
    assert brow["merged_into"] == a["id"]
