"""ADR G3 (owner 2026-09-29, follow-up 2026-09-30): revoked and
withdrawn connections are invisible in the Puls feed — not only the
events edge_invalidated/revert themselves, but also the edge_created of an
edge that no longer exists (valid_to set: invalidated, withdrawn via revert,
ended by a merge). An edge reactivated via revert counts
again."""
from __future__ import annotations

from uuid import UUID

import pytest

from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.revert import revert_event
from ocellio.domain.events import CreateEdge
from ocellio.web.pulse_data import resolve_events


async def _two_projects(seed_node, seed_edge) -> dict[str, str]:
    ids = {"A": await seed_node(kind="project", title="Alpha"),
           "B": await seed_node(kind="project", title="Beta")}
    for key in ("A", "B"):
        ids[f"in_{key}"] = await seed_node(kind="task", title=f"Task {key}")
        await seed_edge(ids[f"in_{key}"], ids[key], label="part_of")
    return ids


async def _link(pool, src: str, dst: str) -> dict:
    return await create_edge(pool, CreateEdge(src_id=UUID(src), dst_id=UUID(dst),
                                              label="mentions", context="dev"), "a1")


async def _edge_titles(pool) -> list[str]:
    async with pool.acquire() as conn:
        events, _ = await resolve_events(conn)
    return [e["title"] for e in events if e["kind"] == "edge"]


@pytest.mark.asyncio
async def test_invalidated_edge_leaves_the_feed_entirely(pool, seed_node, seed_edge):
    ids = await _two_projects(seed_node, seed_edge)
    edge = await _link(pool, ids["in_A"], ids["in_B"])
    assert await _edge_titles(pool) == ["Task A ↔ Task B"]
    await invalidate_edge(pool, edge["id"], "a1")
    assert await _edge_titles(pool) == []


@pytest.mark.asyncio
async def test_reverted_edge_creation_leaves_the_feed(pool, seed_node, seed_edge):
    ids = await _two_projects(seed_node, seed_edge)
    edge = await _link(pool, ids["in_A"], ids["in_B"])
    async with pool.acquire() as conn:
        created = await conn.fetchval(
            "SELECT id FROM events WHERE target_id = $1 AND event_type = 'edge_created'",
            edge["id"])
    await revert_event(pool, created, "a1")
    assert await _edge_titles(pool) == []


@pytest.mark.asyncio
async def test_reactivated_edge_is_back_in_the_feed(pool, seed_node, seed_edge):
    ids = await _two_projects(seed_node, seed_edge)
    edge = await _link(pool, ids["in_A"], ids["in_B"])
    await invalidate_edge(pool, edge["id"], "a1")
    async with pool.acquire() as conn:
        invalidation = await conn.fetchval(
            "SELECT id FROM events WHERE target_id = $1 AND event_type = 'edge_invalidated'",
            edge["id"])
    await revert_event(pool, invalidation, "a1")
    assert await _edge_titles(pool) == ["Task A ↔ Task B"]
