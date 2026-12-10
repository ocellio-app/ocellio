"""ADR-AZ 06aca125 WP-AZ1 — the agent binding (properties.agent_user_id) is
written only by an admin user (§5.1, §5.2, fixture 5).

A node carries a binding when its stored properties are an object holding the
key, null included. A patch naming the key, a replacement that adds, drops or
changes it, and archiving a bound node are binding writes. Everything else the
bot may still do on its project (OD3).
"""
from __future__ import annotations

import json

import pytest

from ocellio.auth.scope import agent_binding_sql, has_agent_binding

from _az_helpers import (
    BINDING_DENIED,
    bot_and_admin,
    node_row,
    ot_token,
    patch,
    save,
    set_raw_properties,
)
from _mcp_helpers import call_ok, call_tool


async def _bound_project(pool, admin, bot_id) -> dict:
    p = await save(pool, admin, kind="project", title="auditair",
                   properties={"status": "active"})
    return await patch(pool, admin, p["id"], 1,
                       properties_patch={"agent_user_id": bot_id})


@pytest.mark.asyncio
async def test_fixture5_bot_cannot_remove_its_binding(pool):
    bot_id, bot, _, admin = await bot_and_admin(pool)
    p = await _bound_project(pool, admin, bot_id)
    assert await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": p["version"],
        "properties_patch": {"agent_user_id": None}}) == BINDING_DENIED
    assert (await node_row(pool, p["id"]))["properties"]["agent_user_id"] == bot_id


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["some-user", None])
async def test_bot_cannot_create_a_bound_node(pool, value):
    _, bot, _, _ = await bot_and_admin(pool)
    async with pool.acquire() as conn:
        nodes_before = await conn.fetchval("SELECT count(*) FROM nodes")
    assert await call_tool(pool, bot, "save_entity", {
        "kind": "project", "context": "dev", "title": "mine",
        "properties": {"agent_user_id": value},
        "idempotency_key": "az1-bind"}) == BINDING_DENIED
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM nodes") == nodes_before
        assert await conn.fetchval(
            "SELECT count(*) FROM events WHERE idempotency_key = 'az1-bind'") == 0


@pytest.mark.asyncio
async def test_bot_cannot_drop_or_archive_a_binding(pool):
    bot_id, bot, _, admin = await bot_and_admin(pool)
    p = await _bound_project(pool, admin, bot_id)
    v = p["version"]
    assert await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": v,
        "properties": {"status": "paused"}}) == BINDING_DENIED
    assert await call_tool(pool, bot, "archive_entity",
                           {"id": p["id"], "expected_version": v}) == BINDING_DENIED
    row = await node_row(pool, p["id"])
    assert (row["version"], row["status"]) == (v, "active")


@pytest.mark.asyncio
async def test_bot_cannot_add_a_null_binding_by_replacement(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    p = await save(pool, admin, kind="project", title="P", properties={"status": "active"})
    assert await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": 1,
        "properties": {"agent_user_id": None, "status": "active"}}) == BINDING_DENIED


@pytest.mark.asyncio
async def test_bot_cannot_archive_a_node_with_a_null_binding(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    n = await save(pool, admin, kind="note", title="N", properties={"agent_user_id": None})
    assert await call_tool(pool, bot, "archive_entity",
                           {"id": n["id"], "expected_version": 1}) == BINDING_DENIED


@pytest.mark.asyncio
async def test_admin_user_binds_with_an_ot_token(pool):
    bot_id, _, admin_id, admin = await bot_and_admin(pool)
    p = await save(pool, admin, kind="project", title="P", properties={"status": "active"})
    node = await patch(pool, await ot_token(pool, admin_id, skill_writes=True), p["id"], 1,
                       properties_patch={"agent_user_id": bot_id})
    assert node["properties"]["agent_user_id"] == bot_id


@pytest.mark.asyncio
async def test_bot_keeps_working_on_its_bound_project(pool):
    """Title, body and a replacement that keeps agent_user_id as it is are no
    binding writes (OD3: the bot works in dev)."""
    bot_id, bot, _, admin = await bot_and_admin(pool)
    p = await _bound_project(pool, admin, bot_id)
    p = await patch(pool, bot, p["id"], p["version"], title="auditair (bot)", body="notes")
    p = await patch(pool, bot, p["id"], p["version"],
                    properties={"agent_user_id": bot_id, "status": "paused"})
    row = await node_row(pool, p["id"])
    assert row["properties"] == {"agent_user_id": bot_id, "status": "paused"}


@pytest.mark.asyncio
async def test_non_object_properties_carry_no_binding(pool):
    """Properties stored as a JSON array are unbound: a replacement by the bot
    goes through; a patch naming the key is still a binding write and is
    refused before core would answer invalid_operation."""
    _, bot, _, admin = await bot_and_admin(pool)
    n = await save(pool, admin, kind="note", title="N")
    await set_raw_properties(pool, n["id"], "[1, 2]")
    assert await call_tool(pool, bot, "update_entity", {
        "id": n["id"], "expected_version": 1,
        "properties_patch": {"agent_user_id": "x"}}) == BINDING_DENIED
    await call_ok(pool, bot, "update_entity", {
        "id": n["id"], "expected_version": 1, "properties": {"status": "x"}})


@pytest.mark.asyncio
async def test_an_array_holding_the_key_name_is_no_binding(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    n = await save(pool, admin, kind="note", title="N")
    await set_raw_properties(pool, n["id"], '["agent_user_id"]')
    await call_ok(pool, bot, "archive_entity", {"id": n["id"], "expected_version": 1})
    assert (await node_row(pool, n["id"]))["status"] == "archived"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "{}", '{"agent_user_id": null}', '{"agent_user_id": "x"}', '["agent_user_id"]',
    "[1, 2]", '"agent_user_id"', "null", None])
async def test_sql_and_python_binding_predicates_agree(pool, raw):
    """agent_binding_sql() (merges, consolidation) and has_agent_binding()
    (save/update/archive) are one rule in two forms — they must not drift."""
    async with pool.acquire() as conn:
        in_sql = await conn.fetchval(
            f"SELECT coalesce({agent_binding_sql('t')}, false) "
            "FROM (SELECT $1::jsonb AS properties) t", raw)
    in_python = has_agent_binding(json.loads(raw) if raw is not None else None)
    assert in_sql is in_python
