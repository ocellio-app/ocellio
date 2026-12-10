"""Task 16950805 — the kind scope holds on every write path, not only on reads.

Probe from the F040 review: a token with kinds=['note'] got not_found from
get_entity for a decision node, but update_entity and archive_entity on that
node succeeded, and link_entities(note -> decision) created the edge. Only
check_context and the secret gate ran there. Success next to get_entity's
not_found was also an existence oracle.

Contract under test: a node outside the kind scope is answered exactly like a
missing one — same domain code, same message (with the id swapped) — and
nothing is written. The token's own kinds stay writable.

Kept out of test_write_tools.py (already > 700 lines); the call helpers come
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
from _mcp_helpers import call_ok as _ok, call_tool as _call


@pytest.fixture
async def admin_token(pool: Pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _mint(pool: Pool, scope: Scope, label: str) -> str:
    """A personal token with *scope*, minted through the production path."""
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY created_at LIMIT 1")
        await create_personal_token(
            conn, user_id=str(user_id), token_hash=hash_token(plaintext),
            scope=scope, label=label)
    return plaintext


@pytest.fixture
async def note_token(pool: Pool, admin_token: str) -> str:
    """Write token restricted to kinds=['note'] (every context)."""
    return await _mint(pool, Scope(permission="write", contexts=None, kinds=["note"]),
                       "kind-scope-note")


@pytest.fixture
async def dev_token(pool: Pool, admin_token: str) -> str:
    """Write token restricted to contexts=['dev'] (every kind)."""
    return await _mint(pool, Scope(permission="write", contexts=["dev"], kinds=None),
                       "kind-scope-dev")


def _masked(payload: dict[str, Any], real_id: str) -> dict[str, Any]:
    """The error envelope with *real_id* replaced, to compare a hidden node's
    answer with a missing node's answer character by character."""
    assert "error" in payload, f"expected an error, got: {payload}"
    error = dict(payload["error"])
    error["message"] = error["message"].replace(real_id, "<id>")
    return error


@pytest.fixture
async def graph(pool: Pool, admin_token: str) -> dict[str, str]:
    """A decision (outside the note scope) and two notes (inside), all in dev."""
    ids: dict[str, str] = {}
    for key, kind in (("decision", "decision"), ("note", "note"), ("note2", "note")):
        saved = await _ok(pool, admin_token, "save_entity", {
            "title": f"kind scope {key}", "context": "dev", "kind": kind})
        ids[key] = saved["node"]["id"]
    return ids


async def _node_row(pool: Pool, node_id: str) -> dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT title, body, status, version FROM nodes WHERE id = $1::uuid", node_id)
    assert row is not None
    return dict(row)


async def _active_edges(pool: Pool, src_id: str, dst_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id = $1::uuid AND dst_id = $2::uuid "
            "AND valid_to IS NULL", src_id, dst_id)


# ---------------------------------------------------------------------------
# update_entity / archive_entity
# ---------------------------------------------------------------------------


async def test_update_entity_out_of_kind_scope_is_not_found(pool, note_token, graph):
    before = await _node_row(pool, graph["decision"])
    hidden = await _call(pool, note_token, "update_entity", {
        "id": graph["decision"], "expected_version": 1, "body": "overwritten"})
    missing_id = str(uuid.uuid4())
    missing = await _call(pool, note_token, "update_entity", {
        "id": missing_id, "expected_version": 1, "body": "overwritten"})

    assert _masked(hidden, graph["decision"]) == _masked(missing, missing_id)
    assert hidden["error"]["domain_code"] == "not_found"
    assert await _node_row(pool, graph["decision"]) == before


async def test_update_entity_properties_patch_out_of_kind_scope_is_not_found(
        pool, note_token, graph):
    before = await _node_row(pool, graph["decision"])
    hidden = await _call(pool, note_token, "update_entity", {
        "id": graph["decision"], "expected_version": 1,
        "properties_patch": {"status": "hijacked"}})
    assert hidden["error"]["domain_code"] == "not_found", hidden
    assert await _node_row(pool, graph["decision"]) == before


async def test_archive_entity_out_of_kind_scope_is_not_found(pool, note_token, graph):
    before = await _node_row(pool, graph["decision"])
    hidden = await _call(pool, note_token, "archive_entity", {
        "id": graph["decision"], "expected_version": 1})
    missing_id = str(uuid.uuid4())
    missing = await _call(pool, note_token, "archive_entity", {
        "id": missing_id, "expected_version": 1})

    assert _masked(hidden, graph["decision"]) == _masked(missing, missing_id)
    assert hidden["error"]["domain_code"] == "not_found"
    after = await _node_row(pool, graph["decision"])
    assert after == before and after["status"] == "active"


# ---------------------------------------------------------------------------
# save_entity link targets
# ---------------------------------------------------------------------------


def _linking(field: str, to_id: str) -> dict[str, Any]:
    args: dict[str, Any] = {"title": "link to hidden", "context": "dev", "kind": "note"}
    if field == "part_of":
        args["part_of"] = to_id
    else:
        args["related"] = [{"to_id": to_id, "relation": "relates_to"}]
    return args


@pytest.mark.parametrize("field", ["related", "part_of"])
async def test_save_entity_link_target_out_of_kind_scope_is_not_found(
        pool, note_token, graph, field):
    """The link-target check moved from an inline `is not None` test to
    kind_in_scope; pinned here for a NON-empty kind scope (test_empty_scope.py
    covers []). A decision target answers like a missing id, and nothing is
    written — neither the node nor an edge."""
    hidden = await _call(pool, note_token, "save_entity", _linking(field, graph["decision"]))
    missing_id = str(uuid.uuid4())
    missing = await _call(pool, note_token, "save_entity", _linking(field, missing_id))

    assert _masked(hidden, graph["decision"]) == _masked(missing, missing_id)
    assert hidden["error"]["domain_code"] == "not_found"
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM nodes WHERE title = 'link to hidden'") == 0


# ---------------------------------------------------------------------------
# link_entities / unlink_entity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction", ["note_to_decision", "decision_to_note"])
async def test_link_entities_out_of_kind_endpoint_is_not_found(
        pool, note_token, graph, direction):
    src, dst = ((graph["note"], graph["decision"]) if direction == "note_to_decision"
                else (graph["decision"], graph["note"]))
    hidden = await _call(pool, note_token, "link_entities", {
        "src_id": src, "dst_id": dst, "label": "relates_to", "context": "dev"})
    missing = await _call(pool, note_token, "link_entities", {
        "src_id": graph["note"], "dst_id": str(uuid.uuid4()),
        "label": "relates_to", "context": "dev"})

    assert hidden.get("error") == missing.get("error")
    assert hidden["error"]["domain_code"] == "not_found"
    assert await _active_edges(pool, src, dst) == 0


async def test_unlink_entity_edge_to_out_of_kind_node_is_not_found(
        pool, admin_token, note_token, graph):
    edge = await _ok(pool, admin_token, "link_entities", {
        "src_id": graph["note"], "dst_id": graph["decision"],
        "label": "relates_to", "context": "dev"})
    edge_id = edge["edge"]["id"]
    hidden = await _call(pool, note_token, "unlink_entity", {"edge_id": edge_id})
    missing_id = str(uuid.uuid4())
    missing = await _call(pool, note_token, "unlink_entity", {"edge_id": missing_id})

    assert _masked(hidden, edge_id) == _masked(missing, missing_id)
    assert hidden["error"]["domain_code"] == "not_found"
    assert await _active_edges(pool, graph["note"], graph["decision"]) == 1


async def test_unlink_entity_edge_to_foreign_context_node_is_not_found(
        pool, admin_token, dev_token):
    """unlink_entity checked only the edge's own context. An edge in dev may
    point at a node in another context (save_entity related: the edge takes
    the new node's context), and a dev-scoped token never sees that node:
    get_entity answers not_found, get_related drops the edge. Unlinking it
    rewrote the hidden node's neighbourhood and confirmed the edge id, so it
    is answered like a missing edge — the parity with link_entities (B2)."""
    here = await _ok(pool, admin_token, "save_entity", {
        "title": "unlink ctx here", "context": "dev", "kind": "note"})
    there = await _ok(pool, admin_token, "save_entity", {
        "title": "unlink ctx there", "context": "privat", "kind": "note"})
    here_id, there_id = here["node"]["id"], there["node"]["id"]
    edge = await _ok(pool, admin_token, "link_entities", {
        "src_id": here_id, "dst_id": there_id, "label": "relates_to", "context": "dev"})
    edge_id = edge["edge"]["id"]
    assert edge["edge"]["context"] == "dev"

    hidden = await _call(pool, dev_token, "unlink_entity", {"edge_id": edge_id})
    missing_id = str(uuid.uuid4())
    missing = await _call(pool, dev_token, "unlink_entity", {"edge_id": missing_id})

    assert _masked(hidden, edge_id) == _masked(missing, missing_id)
    assert hidden["error"]["domain_code"] == "not_found"
    assert await _active_edges(pool, here_id, there_id) == 1


# ---------------------------------------------------------------------------
# The token's own kind stays writable
# ---------------------------------------------------------------------------


async def test_own_kind_stays_writable(pool, note_token, graph):
    updated = await _ok(pool, note_token, "update_entity", {
        "id": graph["note"], "expected_version": 1, "body": "mine"})
    assert updated["node"]["body"] == "mine"
    linked = await _ok(pool, note_token, "link_entities", {
        "src_id": graph["note"], "dst_id": graph["note2"],
        "label": "relates_to", "context": "dev"})
    await _ok(pool, note_token, "unlink_entity", {"edge_id": linked["edge"]["id"]})
    archived = await _ok(pool, note_token, "archive_entity", {
        "id": graph["note2"], "expected_version": 1})
    assert archived["status"] == "archived"
    assert await _active_edges(pool, graph["note"], graph["note2"]) == 0
