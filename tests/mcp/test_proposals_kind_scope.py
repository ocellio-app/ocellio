"""Curator proposals follow the kind scope of their target nodes.

Review probe P6 (2026-09-29): list_proposals and decide_proposal checked only
the proposal's own context. A token with kinds=['note'] got not_found from
get_entity for a decision node, but list_proposals showed it a merge proposal
of two decision nodes (both ids, rationale with the title), and
decide_proposal(approve) merged a node the token cannot even read.

Contract under test: a proposal whose target nodes the token could not read
(get_entity gate: secret for a non-admin, context or kind outside the scope)
is not listed, and deciding it answers exactly like an unknown proposal id.
Proposals on the token's own kinds stay listable and decidable.

Kept out of test_proposals_tool.py (own harness there); the call helpers come
from _mcp_helpers.py.
"""
from __future__ import annotations

import uuid
from typing import Any

import pytest
from asyncpg import Pool

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as curator_proposals
from ocellio.domain.events import CreateNode
from _mcp_helpers import call_ok as _ok, call_tool as _call


@pytest.fixture
async def admin_token(pool: Pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _mint(pool: Pool, scope: Scope) -> str:
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY created_at LIMIT 1")
        await create_personal_token(
            conn, user_id=str(user_id), token_hash=hash_token(plaintext),
            scope=scope, label="proposals-kind-scope")
    return plaintext


@pytest.fixture
async def note_token(pool: Pool, admin_token: str) -> str:
    """Write token restricted to kinds=['note'] (every context)."""
    return await _mint(pool, Scope(permission="write", contexts=None, kinds=["note"]))


@pytest.fixture
async def writer_token(pool: Pool, admin_token: str) -> str:
    """Unrestricted write token, not admin (no secrets)."""
    return await _mint(pool, Scope(permission="write", contexts=None, kinds=None))


async def _merge_proposal(pool: Pool, kind: str, *, other_kind: str | None = None
                          ) -> tuple[str, str, str]:
    """A pending merge proposal into_id <- from_id in dev; returns
    (into_id, from_id, proposal_id)."""
    into = await create_node(pool, CreateNode(
        title=f"{kind} A", kind=kind, context="dev"), actor="t")
    from_ = await create_node(pool, CreateNode(
        title=f"{kind} A dup", kind=other_kind or kind, context="dev"), actor="t")
    prop = await curator_proposals.create_proposal(
        pool, action_type="merge", payload={"into_id": into["id"], "from_id": from_["id"]},
        confidence=0.95, proposed_by="consolidation",
        target_refs=[into["id"], from_["id"]], context="dev",
        rationale=f"dup of '{kind} A'")
    assert prop is not None
    return str(into["id"]), str(from_["id"]), str(prop["id"])


async def _status(pool: Pool, node_id: str) -> str:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT status FROM nodes WHERE id = $1::uuid", node_id)


async def _decide(pool: Pool, token: str, proposal_id: str, decision: str) -> dict[str, Any]:
    return await _call(pool, token, "decide_proposal",
                       {"proposal_id": proposal_id, "decision": decision})


def _listed(payload: dict[str, Any]) -> set[str]:
    return {p["id"] for p in payload["proposals"]}


# ---------------------------------------------------------------------------
# list_proposals
# ---------------------------------------------------------------------------


async def test_list_hides_proposal_on_out_of_kind_targets(pool, note_token):
    _, _, hidden = await _merge_proposal(pool, "decision")
    _, _, mixed = await _merge_proposal(pool, "note", other_kind="decision")
    _, _, own = await _merge_proposal(pool, "note")
    listed = await _ok(pool, note_token, "list_proposals", {})
    assert _listed(listed) == {own}
    assert "decision A" not in str(listed) and hidden not in str(listed) and mixed not in str(listed)


async def test_list_hides_proposal_on_secret_target_for_non_admin(pool, admin_token,
                                                                  writer_token):
    _, _, secret = await _merge_proposal(pool, "secret")
    assert _listed(await _ok(pool, writer_token, "list_proposals", {})) == set()
    assert _listed(await _ok(pool, admin_token, "list_proposals", {})) == {secret}


# ---------------------------------------------------------------------------
# decide_proposal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_decide_on_out_of_kind_targets_answers_like_unknown_proposal(
        pool, note_token, decision):
    into, from_, hidden = await _merge_proposal(pool, "decision")
    answer = await _decide(pool, note_token, hidden, decision)
    unknown = await _decide(pool, note_token, str(uuid.uuid4()), decision)
    assert answer.get("error") == unknown.get("error")
    assert answer["error"]["domain_code"] == "not_found"
    assert await _status(pool, from_) == "active" and await _status(pool, into) == "active"
    prop = await curator_proposals.get_proposal(pool, hidden)
    assert prop is not None and prop["status"] == "pending"


async def test_revert_on_out_of_kind_targets_answers_like_unknown_proposal(
        pool, admin_token, note_token):
    _, from_, hidden = await _merge_proposal(pool, "decision")
    await _ok(pool, admin_token, "decide_proposal",
              {"proposal_id": hidden, "decision": "approve"})
    assert await _status(pool, from_) == "merged"
    answer = await _decide(pool, note_token, hidden, "revert")
    unknown = await _decide(pool, note_token, str(uuid.uuid4()), "revert")
    assert answer.get("error") == unknown.get("error")
    assert await _status(pool, from_) == "merged"


async def test_decide_on_secret_target_answers_like_unknown_proposal_for_non_admin(
        pool, writer_token):
    _, from_, secret = await _merge_proposal(pool, "secret")
    answer = await _decide(pool, writer_token, secret, "approve")
    unknown = await _decide(pool, writer_token, str(uuid.uuid4()), "approve")
    assert answer.get("error") == unknown.get("error")
    assert await _status(pool, from_) == "active"


async def test_own_kind_proposal_stays_decidable(pool, note_token):
    into, from_, own = await _merge_proposal(pool, "note")
    decided = await _ok(pool, note_token, "decide_proposal",
                        {"proposal_id": own, "decision": "approve"})
    assert decided["proposal"]["status"] == "approved"
    assert await _status(pool, from_) == "merged" and await _status(pool, into) == "active"
