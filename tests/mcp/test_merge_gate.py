"""ADR-AZ 06aca125 WP-AZ1 — merges and reverts over decide_proposal (§5.2,
fixture 6).

The structure lock holds for every decider, admin users included: a bound
endpoint (null binding too) or a skill paired with a non-skill node is never
merged. Skill with skill needs an admin user, and so does reverting a merge
that touches a skill or a binding.
"""
from __future__ import annotations

import pytest

from ocellio.core.nodes import create_node
from ocellio.curator import apply as A
from ocellio.curator import proposals as P
from ocellio.domain.errors import InvalidOperation, PermissionDenied
from ocellio.domain.events import CreateNode

from _az_helpers import bot_and_admin, node_row, ot_token, patch
from _mcp_helpers import call_ok, call_tool

FIXTURE_6 = {"error": {
    "code": -32603, "domain_code": "apply_failed",
    "message": "apply_failed: agent binding cannot be merged; move it with update_entity"}}


async def _node(pool, title, kind="project", properties=None):
    return await create_node(pool, CreateNode(
        title=title, kind=kind, context="dev", properties=properties or {}), actor="t")


async def _merge(pool, into, frm):
    return await P.create_proposal(
        pool, action_type="merge",
        payload={"into_id": into["id"], "from_id": frm["id"]},
        confidence=0.97, proposed_by="consolidation",
        target_refs=[into["id"], frm["id"]], context="dev", rationale="near-duplicate")


async def _skills(pool):
    return (await _node(pool, "runbook", kind="skill", properties={"name": "runbook"}),
            await _node(pool, "runbook", kind="skill",
                        properties={"name": "runbook", "version": "v2.0.0"}))


async def _decide(pool, token, proposal, decision):
    return await call_tool(pool, token, "decide_proposal",
                           {"proposal_id": str(proposal["id"]), "decision": decision})


async def _status(pool, proposal) -> str:
    return (await P.get_proposal(pool, proposal["id"]))["status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_to_bot", [True, False], ids=["bound", "null-binding"])
async def test_fixture6_a_bound_endpoint_blocks_the_merge_for_an_admin_user(pool,
                                                                            bound_to_bot):
    bot_id, _, admin_id, _ = await bot_and_admin(pool)
    into = await _node(pool, "Projekt A")
    frm = await _node(pool, "Projekt A (bot)",
                      properties={"agent_user_id": bot_id if bound_to_bot else None})
    p = await _merge(pool, into, frm)
    admin_ot = await ot_token(pool, admin_id, skill_writes=True)
    assert await _decide(pool, admin_ot, p, "approve") == FIXTURE_6
    assert await _status(pool, p) == "pending"
    assert "agent_user_id" not in (await node_row(pool, str(into["id"])))["properties"]
    frm_row = await node_row(pool, str(frm["id"]))
    assert frm_row["status"] == "active"
    assert frm_row["properties"]["agent_user_id"] == (bot_id if bound_to_bot else None)


@pytest.mark.asyncio
async def test_a_skill_and_a_non_skill_node_never_merge(pool):
    _, _, admin_id, _ = await bot_and_admin(pool)
    p = await _merge(pool, await _node(pool, "runbook", kind="skill",
                                       properties={"name": "runbook"}),
                     await _node(pool, "runbook", kind="note"))
    admin_ot = await ot_token(pool, admin_id, skill_writes=True)
    got = await _decide(pool, admin_ot, p, "approve")
    assert got["error"]["domain_code"] == "apply_failed"
    assert got["error"]["message"] == "apply_failed: cannot merge a skill with a non-skill node"
    assert await _status(pool, p) == "pending"


@pytest.mark.asyncio
async def test_skill_with_skill_needs_an_admin_user_to_approve(pool):
    _, bot, _, _ = await bot_and_admin(pool)
    p = await _merge(pool, *await _skills(pool))
    got = await _decide(pool, bot, p, "approve")
    assert got["error"]["domain_code"] == "permission_denied"
    assert got["error"]["message"] == (
        "permission_denied: merging a skill node requires an admin user")
    assert await _status(pool, p) == "pending"


@pytest.mark.asyncio
async def test_admin_user_merges_and_reverts_two_skills_the_bot_cannot_revert(pool):
    _, bot, admin_id, _ = await bot_and_admin(pool)
    admin_ot = await ot_token(pool, admin_id, skill_writes=True)
    into, frm = await _skills(pool)
    p = await _merge(pool, into, frm)
    approved = await call_ok(pool, admin_ot, "decide_proposal",
                             {"proposal_id": str(p["id"]), "decision": "approve"})
    assert approved["proposal"]["status"] == "approved"
    got = await _decide(pool, bot, p, "revert")
    assert got["error"]["message"] == ("permission_denied: reverting a merge that "
                                       "touches a skill or an agent binding requires "
                                       "an admin user")
    reverted = await call_ok(pool, admin_ot, "decide_proposal",
                             {"proposal_id": str(p["id"]), "decision": "revert"})
    assert reverted["proposal"]["status"] == "reverted"
    assert (await node_row(pool, str(frm["id"])))["status"] == "active"


@pytest.mark.asyncio
async def test_bot_cannot_revert_a_merge_that_touches_a_binding(pool):
    """The binding arrives after the merge (an admin user binds the surviving
    node); undoing the merge now touches it and needs an admin user."""
    bot_id, bot, _, admin = await bot_and_admin(pool)
    into, frm = await _node(pool, "Projekt C"), await _node(pool, "Projekt C (2)")
    p = await _merge(pool, into, frm)
    await call_ok(pool, admin, "decide_proposal",
                  {"proposal_id": str(p["id"]), "decision": "approve"})
    row = await node_row(pool, str(into["id"]))
    await patch(pool, admin, str(into["id"]), row["version"],
                properties_patch={"agent_user_id": bot_id})
    got = await _decide(pool, bot, p, "revert")
    assert got["error"]["domain_code"] == "permission_denied"
    assert await _status(pool, p) == "approved"


@pytest.mark.asyncio
async def test_a_skill_merge_is_never_auto_applied(pool):
    """Refused before the admin-user check: even an admin user's id as
    decider does not let an auto_applied skill merge through."""
    _, _, admin_id, _ = await bot_and_admin(pool)
    into, frm = await _skills(pool)
    p = await _merge(pool, into, frm)
    with pytest.raises(InvalidOperation) as exc:
        await A.apply_proposal(pool, p, decided_by=admin_id, status="auto_applied")
    assert type(exc.value) is InvalidOperation
    assert str(exc.value) == ("merging skill nodes is admin-confirmed only and can "
                              "never be auto-applied")
    assert await _status(pool, p) == "pending"
    assert (await node_row(pool, str(frm["id"])))["status"] == "active"


@pytest.mark.asyncio
async def test_an_admin_credential_does_not_make_a_bot_an_admin_user(pool):
    """users.is_admin decides, never the credential: decider_is_admin=True
    for the bot user is still refused, on approve and on revert."""
    bot_id, _, admin_id, _ = await bot_and_admin(pool)
    p = await _merge(pool, *await _skills(pool))
    with pytest.raises(PermissionDenied):
        await A.apply_proposal(pool, p, decided_by=bot_id, decider_is_admin=True)
    approved = await A.apply_proposal(pool, p, decided_by=admin_id)
    with pytest.raises(PermissionDenied):
        await A.revert_proposal(pool, approved, bot_id, decider_is_admin=True)
    assert await _status(pool, p) == "approved"
