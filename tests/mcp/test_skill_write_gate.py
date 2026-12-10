"""ADR-AZ 06aca125 WP-AZ1 — skill writes and the version rule of the
update/archive gate (§5.2, §5.7 fixtures 1–3).

The gate judges the read state only when expected_version equals the read
version; above it the gate answers version_conflict itself, below it core
answers unchanged (replay or conflict) and cannot write.
"""
from __future__ import annotations

import uuid

import pytest

import ocellio.mcp.tools.nodes as mcp_nodes
from ocellio.auth.scope import Scope, is_admin_user
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.domain.events import UpdateNode

from _az_helpers import (
    SKILL_DENIED,
    bot_and_admin,
    node_row,
    ot_token,
    save,
    user_with_token,
)
from _mcp_helpers import call_ok, call_tool


async def _counts(pool) -> tuple[int, int]:
    async with pool.acquire() as conn:
        return (await conn.fetchval("SELECT count(*) FROM nodes"),
                await conn.fetchval(
                    "SELECT count(*) FROM events WHERE idempotency_key = 'az1-fx1'"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["skill", "Skill", "s-kill"])
async def test_fixture1_bot_cannot_save_a_skill(pool, kind):
    _, bot, _, _ = await bot_and_admin(pool)
    nodes_before, _ = await _counts(pool)
    payload = await call_tool(pool, bot, "save_entity", {
        "kind": kind, "context": "dev", "title": "Skill: coding-agent",
        "properties": {"name": "coding-agent", "version": "v9.9.9"},
        "idempotency_key": "az1-fx1"})
    assert payload == SKILL_DENIED
    assert await _counts(pool) == (nodes_before, 0)


@pytest.mark.asyncio
async def test_admin_user_writes_skills_with_write_tokens(pool):
    """users.is_admin decides, not the token: the admin user's pt_ write token
    and its ot_ token (OAuth never carries admin) both write a skill."""
    admin_id, admin = await user_with_token(pool, admin=True)
    admin_ot = await ot_token(pool, admin_id, skill_writes=True)  # consent tick (AUTH-04)
    for token, name in ((admin, "az-pt"), (admin_ot, "az-ot")):
        node = await save(pool, token, kind="skill", title=name,
                          properties={"name": name})
        assert node["kind"] == "skill"


@pytest.mark.asyncio
async def test_is_admin_user_fails_closed(pool):
    """users.is_admin AND is_active, one lookup; anything else is no admin user."""
    bot_id, _, admin_id, _ = await bot_and_admin(pool)
    async with pool.acquire() as conn:
        assert await is_admin_user(conn, admin_id)
        assert not await is_admin_user(conn, bot_id)
        for value in ("curator", "webhook:generic:ci", None, str(uuid.uuid4())):
            assert not await is_admin_user(conn, value)
        await conn.execute("UPDATE users SET is_active = false WHERE id = $1::uuid",
                           admin_id)
        assert not await is_admin_user(conn, admin_id)


@pytest.mark.asyncio
async def test_admin_scoped_token_of_a_bot_user_cannot_save_a_skill(pool):
    """users.is_admin decides, never the token: no app path issues an admin
    token to a non-admin user today, but if one existed it would not help."""
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="AZ bot", is_admin=False)
        await create_personal_token(conn, user_id=user["id"],
                                    token_hash=hash_token(plaintext),
                                    scope=Scope(permission="admin"), label="az")
    assert await call_tool(pool, plaintext, "save_entity", {
        "kind": "skill", "context": "dev", "title": "x",
        "properties": {"name": "x"}}) == SKILL_DENIED


@pytest.mark.asyncio
async def test_bot_update_and_archive_on_a_skill_are_denied(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    a = await save(pool, admin, kind="skill", title="coding-agent", body="# fixture",
                   properties={"name": "coding-agent", "version": "v1.2.4"})
    assert await call_tool(pool, bot, "update_entity",
                           {"id": a["id"], "expected_version": 1, "body": "x"}) == SKILL_DENIED
    assert await call_tool(pool, bot, "archive_entity",
                           {"id": a["id"], "expected_version": 1}) == SKILL_DENIED
    row = await node_row(pool, a["id"])
    assert (row["version"], row["status"], row["body"]) == (1, "active", "# fixture")


@pytest.mark.asyncio
async def test_skill_in_a_foreign_context_answers_like_a_missing_node(pool):
    """Task 06abbce9: a foreign-context node — skill or not — answers like a
    missing id; neither the skill gate nor the context is revealed."""
    _, bot, _, admin = await bot_and_admin(pool)
    skill = await save(pool, admin, kind="skill", title="other skill", context="other",
                       properties={"name": "other-skill"})
    note = await save(pool, admin, kind="note", title="other note", context="other")
    got = [await call_tool(pool, bot, "update_entity",
                           {"id": n["id"], "expected_version": 1, "body": "x"})
           for n in (skill, note)]
    assert got[0]["error"]["domain_code"] == "not_found"
    assert got[0]["error"]["message"] != SKILL_DENIED["error"]["message"]
    assert "other" not in got[0]["error"]["message"]
    assert got[0]["error"]["message"].replace(skill["id"], "<id>") == \
        got[1]["error"]["message"].replace(note["id"], "<id>")


@pytest.mark.asyncio
async def test_wrong_expected_version_is_a_conflict_above_and_below(pool):
    """E=2 is refused by the gate; E=0 by core for update_entity and by the
    gate for archive_entity — the same envelope every time, and the skill
    stays untouched."""
    _, bot, _, admin = await bot_and_admin(pool)
    a = await save(pool, admin, kind="skill", title="coding-agent",
                   properties={"name": "coding-agent"})
    for tool, extra in (("update_entity", {"body": "x"}), ("archive_entity", {})):
        for expected in (2, 0):
            got = await call_tool(pool, bot, tool,
                                  {"id": a["id"], "expected_version": expected, **extra})
            assert got["error"]["code"] == -32004, (tool, expected, got)
            assert got["error"]["message"] == (
                f"version_conflict: version_conflict: {a['id']} is at 1, "
                f"you sent {expected}")
            assert got["error"]["data"] == {
                "domain_code": "version_conflict", "entity_id": a["id"],
                "current_version": 1, "expected_version": expected}
    row = await node_row(pool, a["id"])
    assert (row["version"], row["status"]) == (1, "active")


@pytest.mark.asyncio
async def test_own_replay_below_the_read_version_returns_current_state(pool):
    """A retried write of the bot (same key, version already advanced) is a
    replay: core answers with the current state, nothing new is written."""
    _, bot, _, admin = await bot_and_admin(pool)
    task = await save(pool, admin, kind="task", title="T", properties={"status": "open"})
    args = {"id": task["id"], "expected_version": 1, "idempotency_key": "az1-replay",
            "properties_patch": {"status": "in_progress"}}
    first = await call_ok(pool, bot, "update_entity", args)
    again = await call_ok(pool, bot, "update_entity", args)
    assert first["node"]["version"] == again["node"]["version"] == 2
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM events WHERE idempotency_key LIKE 'mcp:%:az1-replay'") == 1


async def _project(pool, admin):
    return await save(pool, admin, kind="project", title="P",
                      properties={"status": "active"})


@pytest.mark.asyncio
async def test_toctou_update_above_the_read_version_never_reaches_core(pool, monkeypatch):
    _, bot, _, admin = await bot_and_admin(pool)
    p = await _project(pool, admin)
    calls: list = []
    real = mcp_nodes.update_node

    async def spy(*args, **kwargs):
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(mcp_nodes, "update_node", spy)
    # Positive control: below the read version the call does reach core.
    await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": 0, "properties": {"status": "paused"}})
    assert len(calls) == 1
    calls.clear()
    got = await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": 2, "properties": {"status": "paused"}})
    assert got["error"]["domain_code"] == "version_conflict"
    assert got["error"]["data"]["current_version"] == 1
    assert calls == []


@pytest.mark.asyncio
async def test_toctou_update_binding_set_after_the_gate_wins(pool, monkeypatch):
    """The gate saw an unbound project; an admin binds it before core locks the
    row. core refuses the stale version, so the bot's replacement cannot drop
    the binding."""
    bot_id, bot, admin_id, admin = await bot_and_admin(pool)
    p = await _project(pool, admin)
    real = mcp_nodes.update_node

    async def bind_first(pool_, cmd, actor, **kwargs):
        await real(pool_, UpdateNode(id=cmd.id, expected_version=1,
                                     properties_patch={"agent_user_id": bot_id}),
                   actor=admin_id)
        return await real(pool_, cmd, actor, **kwargs)

    monkeypatch.setattr(mcp_nodes, "update_node", bind_first)
    got = await call_tool(pool, bot, "update_entity", {
        "id": p["id"], "expected_version": 1, "properties": {"status": "paused"}})
    assert got["error"]["domain_code"] == "version_conflict"
    row = await node_row(pool, p["id"])
    assert row["version"] == 2 and row["properties"]["agent_user_id"] == bot_id


@pytest.mark.asyncio
async def test_toctou_archive_above_the_read_version_never_reaches_core(pool, monkeypatch):
    _, bot, _, admin = await bot_and_admin(pool)
    p = await _project(pool, admin)
    calls: list = []
    real = mcp_nodes.archive_node

    async def spy(*args, **kwargs):
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(mcp_nodes, "archive_node", spy)
    # Positive control: a valid archive of another node does reach core.
    other = await save(pool, admin, kind="note", title="throwaway")
    await call_ok(pool, bot, "archive_entity", {"id": other["id"], "expected_version": 1})
    assert len(calls) == 1
    calls.clear()
    got = await call_tool(pool, bot, "archive_entity", {"id": p["id"], "expected_version": 2})
    assert got["error"]["domain_code"] == "version_conflict"
    assert calls == []


@pytest.mark.asyncio
async def test_toctou_archive_binding_set_after_the_gate_wins(pool, monkeypatch):
    bot_id, bot, admin_id, admin = await bot_and_admin(pool)
    p = await _project(pool, admin)
    real_archive = mcp_nodes.archive_node
    real_update = mcp_nodes.update_node

    async def bind_first(pool_, node_id, expected_version, actor):
        await real_update(pool_, UpdateNode(id=node_id, expected_version=1,
                                            properties_patch={"agent_user_id": bot_id}),
                          actor=admin_id)
        return await real_archive(pool_, node_id, expected_version, actor=actor)

    monkeypatch.setattr(mcp_nodes, "archive_node", bind_first)
    got = await call_tool(pool, bot, "archive_entity", {"id": p["id"], "expected_version": 1})
    assert got["error"]["domain_code"] == "version_conflict"
    row = await node_row(pool, p["id"])
    assert (row["status"], row["properties"]["agent_user_id"]) == ("active", bot_id)


@pytest.mark.asyncio
async def test_fixture2_bot_loads_a_skill(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    a = await save(pool, admin, kind="skill", title="coding-agent", body="# fixture",
                   properties={"name": "coding-agent", "version": "v1.2.4"})
    assert await call_tool(pool, bot, "load_skill", {"query": "coding-agent"}) == {
        "skill": {"id": a["id"], "name": "coding-agent", "description": None,
                  "version": "v1.2.4", "category": None, "trigger_phrases": [],
                  "context": "dev", "body": "# fixture"},
        "match_tier": "name"}


@pytest.mark.asyncio
async def test_fixture3_name_duplicate_is_ambiguous(pool):
    _, _, _, admin = await bot_and_admin(pool)
    a = await save(pool, admin, kind="skill", title="coding-agent", body="# fixture",
                   properties={"name": "coding-agent", "version": "v1.2.4"})
    b = await save(pool, admin, kind="skill", title="coding-agent", body="# fixture",
                   properties={"name": "coding-agent", "version": "v9.9.9"})
    assert await call_tool(pool, admin, "load_skill", {"query": "coding-agent"}) == {
        "error": {
            "code": -32603,
            "message": "skill_ambiguous: multiple active skills share this name",
            "domain_code": "skill_ambiguous",
            "data": {"candidates": [
                {"id": b["id"], "name": "coding-agent", "version": "v9.9.9", "context": "dev"},
                {"id": a["id"], "name": "coding-agent", "version": "v1.2.4", "context": "dev"},
            ]}}}


@pytest.mark.asyncio
async def test_ambiguity_order_ties_by_id_and_missing_version_counts_as_v0(pool):
    _, _, _, admin = await bot_and_admin(pool)
    tie_a = await save(pool, admin, kind="skill", title="x", properties={"name": "dup",
                                                                         "version": "v1.0.0"})
    tie_b = await save(pool, admin, kind="skill", title="x", properties={"name": "dup",
                                                                         "version": "v1.0.0"})
    bare = await save(pool, admin, kind="skill", title="x", properties={"name": "Dup"})
    got = await call_tool(pool, admin, "load_skill", {"query": "dup"})
    ids = [c["id"] for c in got["error"]["data"]["candidates"]]
    assert ids == sorted([tie_a["id"], tie_b["id"]]) + [bare["id"]]
