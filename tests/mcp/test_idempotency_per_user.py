"""Idempotency keys are per user (task 06aca800 and 06abbd0f, owner decision
2026-11-27: "prefix the key per user"). A bot can no longer spend a key so that
an admin's later write with the same key is silently not executed, and MCP
callers cannot claim the gh:/src: keys of the GitHub and webhook pushes."""
from __future__ import annotations

import uuid

import pytest

from _az_helpers import bot_and_admin, save
from _mcp_helpers import call_ok, call_tool


@pytest.mark.asyncio
async def test_a_bots_key_does_not_swallow_an_admins_skill(pool):
    bot_id, bot, admin_id, admin = await bot_and_admin(pool)
    key = f"runbook-step-{uuid.uuid4()}"
    note = await save(pool, bot, kind="note", title="bot note", idempotency_key=key)
    skill = await save(pool, admin, kind="skill", title="admin skill",
                       properties={"name": f"sk-{uuid.uuid4().hex[:6]}"}, idempotency_key=key)
    assert skill["id"] != note["id"] and skill["kind"] == "skill"


@pytest.mark.asyncio
async def test_a_bots_key_does_not_swallow_an_admins_update(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    key = f"step-{uuid.uuid4()}"
    task = await save(pool, admin, kind="task", title="T", properties={"status": "open"})
    await call_ok(pool, bot, "update_entity", {
        "id": task["id"], "expected_version": 1, "idempotency_key": key,
        "properties_patch": {"status": "in_progress"}})
    done = await call_ok(pool, admin, "update_entity", {
        "id": task["id"], "expected_version": 2, "idempotency_key": key,
        "properties_patch": {"status": "done"}})
    assert done["node"]["version"] == 3
    assert done["node"]["properties"]["status"] == "done"


@pytest.mark.asyncio
async def test_hook_keys_are_out_of_reach_and_stored_per_user(pool):
    bot_id, bot, _, _ = await bot_and_admin(pool)
    hook_key = f"gh:{uuid.uuid4()}:acme-org/ocellio:abc123"
    await save(pool, bot, kind="note", title="squat attempt", idempotency_key=hook_key)
    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT idempotency_key FROM events WHERE idempotency_key LIKE $1", f"%{hook_key}")
        raw = await conn.fetchval(
            "SELECT count(*) FROM events WHERE idempotency_key = $1", hook_key)
    assert stored == f"mcp:{bot_id}:{hook_key}" and raw == 0


@pytest.mark.asyncio
async def test_own_replay_still_hits_and_errors_name_the_callers_key(pool):
    _, bot, _, _ = await bot_and_admin(pool)
    key = f"own-{uuid.uuid4()}"
    first = await call_ok(pool, bot, "save_entity", {"title": "once", "context": "dev",
                                                     "idempotency_key": key})
    again = await call_ok(pool, bot, "save_entity", {"title": "once", "context": "dev",
                                                     "idempotency_key": key})
    assert again["idempotent_hit"] is True and again["node"]["id"] == first["node"]["id"]
    a, b = first["node"]["id"], (await save(pool, bot, title="b"))["id"]
    clash = await call_tool(pool, bot, "link_entities", {
        "src_id": a, "dst_id": b, "label": "mentions", "context": "dev",
        "idempotency_key": key})
    assert clash["error"]["domain_code"] == "invalid_operation"
    assert f"'{key}'" in clash["error"]["message"] and "mcp:" not in clash["error"]["message"]
