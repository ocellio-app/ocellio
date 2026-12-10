"""OAuth grants change skills only with the consent tick (AUTH-04 part 2).

owner 2026-11-28: "tick on connect". An admin user's ot_ token
without the tick "Also allow changing skills" may not write a skill, move
an agent binding, or approve/revert a merge that touches either. With the
tick the admin-user rules apply as before; the tick never makes a non-admin
an admin.
"""
from __future__ import annotations

import pytest

from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.domain.events import CreateNode

from _az_helpers import bot_and_admin, node_row, ot_token, save, user_with_token
from _mcp_helpers import call_tool

OAUTH_DENIED = {"error": {
    "code": -32003, "domain_code": "permission_denied",
    "message": "permission_denied: this connection may not change skills or agent "
               "bindings — reconnect the app and tick \"Also allow changing skills\" "
               "at consent"}}


@pytest.mark.asyncio
async def test_admin_ot_without_the_tick_writes_no_skill(pool):
    admin_id, _ = await user_with_token(pool, admin=True)
    got = await call_tool(pool, await ot_token(pool, admin_id), "save_entity",
                          {"kind": "skill", "title": "s", "context": "dev",
                           "properties": {"name": "s"}})
    assert got == OAUTH_DENIED
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM nodes WHERE kind = 'skill'") == 0


@pytest.mark.asyncio
async def test_admin_ot_without_the_tick_changes_no_skill_and_no_binding(pool):
    bot_id, _, admin_id, admin = await bot_and_admin(pool)
    skill = await save(pool, admin, kind="skill", title="s", properties={"name": "s"})
    project = await save(pool, admin, kind="project", title="P",
                         properties={"status": "active"})
    ot = await ot_token(pool, admin_id)
    assert await call_tool(pool, ot, "update_entity", {
        "id": skill["id"], "expected_version": 1, "body": "new"}) == OAUTH_DENIED
    assert await call_tool(pool, ot, "archive_entity", {
        "id": skill["id"], "expected_version": 1}) == OAUTH_DENIED
    assert await call_tool(pool, ot, "update_entity", {
        "id": project["id"], "expected_version": 1,
        "properties_patch": {"agent_user_id": bot_id}}) == OAUTH_DENIED
    assert (await node_row(pool, skill["id"]))["version"] == 1
    assert "agent_user_id" not in (await node_row(pool, project["id"]))["properties"]
    # Ordinary nodes are untouched by the tick.
    ok = await call_tool(pool, ot, "update_entity", {
        "id": project["id"], "expected_version": 1, "body": "fine"})
    assert ok["node"]["version"] == 2


@pytest.mark.asyncio
async def test_admin_ot_without_the_tick_cannot_approve_a_skill_merge(pool):
    _, _, admin_id, _ = await bot_and_admin(pool)
    a, b = [await create_node(pool, CreateNode(
        title="runbook", kind="skill", context="dev",
        properties={"name": "runbook", "v": v}), actor="t") for v in (1, 2)]
    p = await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.97, proposed_by="consolidation", target_refs=[a["id"], b["id"]],
        context="dev", rationale="near-duplicate")
    got = await call_tool(pool, await ot_token(pool, admin_id), "decide_proposal",
                          {"proposal_id": str(p["id"]), "decision": "approve"})
    assert got == OAUTH_DENIED
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM proposals WHERE id = $1",
                                   p["id"]) == "pending"


@pytest.mark.asyncio
async def test_the_tick_does_not_make_a_non_admin_an_admin(pool):
    bot_id, _, _, _ = await bot_and_admin(pool)
    got = await call_tool(pool, await ot_token(pool, bot_id, skill_writes=True),
                          "save_entity", {"kind": "skill", "title": "s", "context": "dev",
                                          "properties": {"name": "s"}})
    assert got["error"]["message"] == "permission_denied: skill writes require an admin user"
