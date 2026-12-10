"""F006(b) — UpdateNode.properties_patch: key-level merge of node properties.

properties replaces the whole object (agents lost keys by sending only the
changed one). properties_patch merges instead: top-level keys overwrite, a
None value deletes its key, keys left out stay — RFC 7396 at the top level
only, no deep merge. The merge runs in core.update_node under the row lock,
and the node_updated event stores the RESOLVED full properties in
patch.properties, so ops/rebuild.py and core/revert.py replay it unchanged and
replay equals live. The raw delta sits informational on the payload top level.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from pydantic import ValidationError

from ocellio.core.nodes import create_node, update_node
from ocellio.core.revert import revert_event
from ocellio.domain.errors import InvalidOperation, VersionConflict
from ocellio.domain.events import CreateNode, UpdateNode
from ocellio.domain.ids import new_id
from ocellio.ops.rebuild import rebuild_projection

_BASE: dict[str, Any] = {"status": "open", "priority": "P1", "tags": ["a"]}


async def _node(pool: asyncpg.Pool,
                properties: dict[str, Any] | None = None) -> UUID:
    created = await create_node(pool, CreateNode(
        title="Patch", kind="task", context="dev",
        properties=dict(_BASE) if properties is None else properties),
        actor="t")
    return created["id"]


async def _patch(pool: asyncpg.Pool, node_id: UUID, expected_version: int,
                 delta: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return await update_node(pool, UpdateNode(
        id=node_id, expected_version=expected_version,
        properties_patch=delta, **fields), actor="t")


async def _stored(pool: asyncpg.Pool, node_id: UUID) -> Any:
    async with pool.acquire() as conn:
        raw = await conn.fetchval(
            "SELECT properties::text FROM nodes WHERE id = $1", node_id)
    return json.loads(raw)


async def _last_update(pool: asyncpg.Pool, node_id: UUID) -> asyncpg.Record:
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, payload::text AS payload FROM events "
            "WHERE target_id = $1 AND event_type = 'node_updated' "
            "ORDER BY seq DESC LIMIT 1", node_id)


async def _event_count(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM events")


async def _set_raw_properties(pool: asyncpg.Pool, node_id: UUID,
                              jsonb_literal: str) -> None:
    """Legacy row shapes no current writer produces (CreateNode.properties is
    a dict), so they are set by SQL."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = $1::jsonb WHERE id = $2",
            jsonb_literal, node_id)


async def _until_a_session_waits_on_a_lock(pool: asyncpg.Pool) -> None:
    """Poll until some session of this database is blocked on a lock — proof
    that the patch is waiting, where a sleep would only hope so."""
    async with pool.acquire() as conn, asyncio.timeout(5):
        while not await conn.fetchval(
                "SELECT count(*) > 0 FROM pg_stat_activity "
                "WHERE datname = current_database() "
                "AND wait_event_type = 'Lock'"):
            await asyncio.sleep(0.02)


async def _snapshot(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, kind, title, body, properties::text, context, status, "
            "version FROM nodes ORDER BY id")
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Domain — UpdateNode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("properties", "patch"), [
    ({"status": "done"}, {"priority": "P2"}), ({}, {})],
    ids=["both-filled", "both-empty"])
def test_update_node_rejects_properties_together_with_patch(
        properties: dict[str, Any], patch: dict[str, Any]) -> None:
    # Replace and merge in one command have no single meaning — refused
    # even when both are empty, so a caller never guesses which one won.
    with pytest.raises(ValidationError, match="mutually exclusive"):
        UpdateNode(id=new_id(), expected_version=1,
                   properties=properties, properties_patch=patch)


def test_update_node_keeps_none_values_of_the_patch() -> None:
    # None is the delete marker — the model must not strip it.
    cmd = UpdateNode(id=new_id(), expected_version=1,
                     properties_patch={"priority": None})
    assert cmd.properties_patch == {"priority": None}


# ---------------------------------------------------------------------------
# Core — merge semantics
# ---------------------------------------------------------------------------


async def test_patch_overwrites_given_keys_and_keeps_the_rest(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    updated = await _patch(pool, nid, 1, {"status": "done", "owner": "owner"})
    assert updated["version"] == 2
    assert await _stored(pool, nid) == {**_BASE, "status": "done",
                                        "owner": "owner"}


async def test_patch_null_deletes_key_and_missing_key_is_ignored(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    await _patch(pool, nid, 1, {"priority": None, "never_set": None})
    assert await _stored(pool, nid) == {"status": "open", "tags": ["a"]}


async def test_patch_leaves_stored_nulls_of_untouched_keys_alone(
        pool: asyncpg.Pool) -> None:
    # Only a null IN THE PATCH deletes; a null already stored under a key the
    # patch does not name is data and stays.
    nid = await _node(pool, {"status": "open", "legacy": None})
    await _patch(pool, nid, 1, {"status": "done"})
    assert await _stored(pool, nid) == {"status": "done", "legacy": None}


async def test_patch_is_shallow(pool: asyncpg.Pool) -> None:
    nid = await _node(pool, {"meta": {"x": 1, "y": 2}, "tags": ["a", "b"]})
    await _patch(pool, nid, 1, {"meta": {"x": 9}, "tags": ["c"]})
    assert await _stored(pool, nid) == {"meta": {"x": 9}, "tags": ["c"]}


async def test_empty_patch_changes_no_properties_like_an_update_naming_no_field(
        pool: asyncpg.Pool) -> None:
    """{} is a no-op for properties. The update itself still counts, exactly
    as an update that names no field did before properties_patch existed:
    version + 1 and a node_updated event with an empty patch."""
    patched, bare = await _node(pool), await _node(pool)
    by_patch = await _patch(pool, patched, 1, {})
    by_nothing = await update_node(
        pool, UpdateNode(id=bare, expected_version=1), actor="t")
    assert by_patch["version"] == by_nothing["version"] == 2
    assert await _stored(pool, patched) == _BASE
    patch_payload = json.loads((await _last_update(pool, patched))["payload"])
    bare_payload = json.loads((await _last_update(pool, bare))["payload"])
    assert patch_payload == bare_payload == {
        "patch": {}, "pre_image": {"title": "Patch", "body": None,
                                   "properties": _BASE}}


async def test_patch_on_stored_json_null_merges_into_empty_object(
        pool: asyncpg.Pool) -> None:
    # jsonb 'null' means "no properties" (same reading as the MCP
    # formatter props_to_obj), so the patch lands on {}.
    nid = await _node(pool)
    await _set_raw_properties(pool, nid, "null")
    await _patch(pool, nid, 1, {"status": "open"})
    assert await _stored(pool, nid) == {"status": "open"}


async def test_patch_on_stored_non_object_fails_loudly_without_writing(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    await _set_raw_properties(pool, nid, "[1, 2]")
    events_before = await _event_count(pool)
    with pytest.raises(InvalidOperation, match="not a JSON object"):
        await _patch(pool, nid, 1, {"status": "open"})
    assert await _stored(pool, nid) == [1, 2]
    assert await _event_count(pool) == events_before


# ---------------------------------------------------------------------------
# Event sourcing — event form, rebuild, revert
# ---------------------------------------------------------------------------


async def test_event_stores_resolved_properties_and_old_pre_image(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    delta = {"status": "done", "priority": None}
    await _patch(pool, nid, 1, delta, title="Renamed")
    payload = json.loads((await _last_update(pool, nid))["payload"])
    # Full resolved object, not the delta: rebuild/revert set it as a whole.
    assert payload["patch"] == {"title": "Renamed",
                                "properties": {"status": "done", "tags": ["a"]}}
    assert payload["pre_image"]["properties"] == _BASE
    # Informational only, and outside patch so the web history does not list
    # properties twice.
    assert payload["properties_patch"] == delta


async def test_rebuild_equals_live_after_patch_updates(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    await _patch(pool, nid, 1, {"status": "in_progress"})
    await _patch(pool, nid, 2, {"priority": None, "owner": "owner"})
    await update_node(pool, UpdateNode(id=nid, expected_version=3,
                                       properties={"status": "blocked"}),
                      actor="t")
    await _patch(pool, nid, 4, {"reason": "waiting"}, body="note")
    before = await _snapshot(pool)
    await rebuild_projection(pool)
    assert await _snapshot(pool) == before
    assert await _stored(pool, nid) == {"status": "blocked", "reason": "waiting"}


async def test_revert_restores_properties_from_before_the_patch(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    await _patch(pool, nid, 1, {"status": "done", "priority": None})
    assert await _stored(pool, nid) == {"status": "done", "tags": ["a"]}
    await revert_event(pool, (await _last_update(pool, nid))["id"], actor="t")
    assert await _stored(pool, nid) == _BASE


# ---------------------------------------------------------------------------
# Locking and idempotent replay
# ---------------------------------------------------------------------------


async def test_patch_with_stale_version_raises_conflict(
        pool: asyncpg.Pool) -> None:
    nid = await _node(pool)
    await update_node(pool, UpdateNode(id=nid, expected_version=1,
                                       title="moved on"), actor="t")
    with pytest.raises(VersionConflict):
        await _patch(pool, nid, 1, {"status": "done"})
    assert await _stored(pool, nid) == _BASE


async def test_parallel_patches_from_one_version_let_exactly_one_win(
        pool: asyncpg.Pool) -> None:
    """Two agents patch different keys from the same version. A merge must
    not stack the second delta onto the first: one wins, the other gets
    version_conflict and has to re-read."""
    nid = await _node(pool)
    results = await asyncio.gather(
        _patch(pool, nid, 1, {"a": 1}), _patch(pool, nid, 1, {"b": 2}),
        return_exceptions=True)
    won = [r for r in results if isinstance(r, dict)]
    lost = [r for r in results if isinstance(r, VersionConflict)]
    assert (len(won), len(lost)) == (1, 1), results
    assert won[0]["version"] == 2
    assert await _stored(pool, nid) in ({**_BASE, "a": 1}, {**_BASE, "b": 2})
    async with pool.acquire() as conn:
        updates = await conn.fetchval(
            "SELECT count(*) FROM events "
            "WHERE target_id = $1 AND event_type = 'node_updated'", nid)
    assert updates == 1


async def test_patch_merges_into_the_row_as_it_is_after_the_lock_wait(
        pool: asyncpg.Pool) -> None:
    """The merge base is read under FOR UPDATE, not before it. A writer holds
    the row lock and changes properties while the patch waits; the patch
    has to merge into that state. The writer leaves the version alone on
    purpose: a bumped version would turn the patch into version_conflict
    and hide where the merge base was read."""
    nid = await _node(pool)
    async with pool.acquire() as writer:
        async with writer.transaction():
            await writer.execute(
                "SELECT 1 FROM nodes WHERE id = $1 FOR UPDATE", nid)
            patching = asyncio.create_task(_patch(pool, nid, 1, {"b": 2}))
            await _until_a_session_waits_on_a_lock(pool)
            await writer.execute(
                "UPDATE nodes SET properties = properties || '{\"x\": 9}'::jsonb "
                "WHERE id = $1", nid)
    patched = await patching
    assert patched["version"] == 2
    assert await _stored(pool, nid) == {**_BASE, "x": 9, "b": 2}


async def test_replay_with_same_key_returns_current_state_without_merging_again(
        pool: asyncpg.Pool) -> None:
    """A retried patch must not be applied a second time: between the first
    attempt and its retry another writer moved status on, and the retry has
    to hand back that current state instead of re-merging its own delta."""
    nid = await _node(pool)
    first = await _patch(pool, nid, 1, {"status": "done"},
                         idempotency_key="patch-k")
    assert first["version"] == 2
    await _patch(pool, nid, 2, {"status": "blocked"})
    events_before = await _event_count(pool)
    replay = await _patch(pool, nid, 1, {"status": "done"},
                          idempotency_key="patch-k")
    assert replay["version"] == 3
    assert await _stored(pool, nid) == {**_BASE, "status": "blocked"}
    assert await _event_count(pool) == events_before
