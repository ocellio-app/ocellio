"""Task 16950805 — a stored [] in scope_kinds or scope_contexts means
"unrestricted" in EVERY path, exactly like NULL (the auth/scope.py contract).

Before the fix get_entity, search_entities, context_load, get_related and the
save_entity link targets read scope_kinds=[] as "nothing readable", while
check_kind, list_entities and lint_graph read it as unrestricted: a token that
could write every kind but read none. scope_contexts=[] was already read as
unrestricted everywhere; it is pinned here so the two columns cannot drift
apart again.

Since a34 a [] is minted as None (auth/scope_canon.py), so such a row only
exists from before F040 or from manual SQL. It is written with raw SQL here on
purpose, past create_personal_token.

Kept out of test_read_tools.py / test_write_tools.py (both > 700 lines); the
call helpers come from _mcp_helpers.py.
"""
from __future__ import annotations

import pytest
from asyncpg import Pool

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.embed.client import StubEmbedder
from ocellio.embed.worker import run_once
from _mcp_helpers import call_ok as _ok

MARKER = "zqemptyscope"

# Fixed identifiers only — interpolated into the INSERT below.
EMPTY_COLUMNS = ("scope_kinds", "scope_contexts")


@pytest.fixture
async def admin_token(pool: Pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


@pytest.fixture(params=EMPTY_COLUMNS)
async def empty_token(request: pytest.FixtureRequest, pool: Pool, admin_token: str) -> str:
    """A write token whose scope_kinds OR scope_contexts is a stored []."""
    column: str = request.param
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY created_at LIMIT 1")
        stored = await conn.fetchval(
            f"INSERT INTO personal_tokens (user_id, token_hash, label, "
            f"scope_permission, {column}) VALUES ($1, $2, 'empty-scope', 'write', "
            f"'{{}}'::text[]) RETURNING {column}",
            user_id, hash_token(plaintext))
    assert stored == [], f"{column} must be stored as [], got {stored!r}"
    return plaintext


@pytest.fixture
async def graph(pool: Pool, admin_token: str) -> dict[str, str]:
    """A decision and a note in dev, linked note -> decision, embedded."""
    decision = await _ok(pool, admin_token, "save_entity", {
        "title": f"EmptyScopeDecision {MARKER}", "context": "dev", "kind": "decision"})
    note = await _ok(pool, admin_token, "save_entity", {
        "title": f"EmptyScopeNote {MARKER}", "context": "dev", "kind": "note"})
    ids = {"decision": decision["node"]["id"], "note": note["node"]["id"]}
    await _ok(pool, admin_token, "link_entities", {
        "src_id": ids["note"], "dst_id": ids["decision"],
        "label": "relates_to", "context": "dev"})
    await run_once(pool, StubEmbedder())
    return ids


# ---------------------------------------------------------------------------
# Read paths
# ---------------------------------------------------------------------------


async def test_get_entity_reads_every_kind(pool, empty_token, graph):
    got = await _ok(pool, empty_token, "get_entity", {"id": graph["decision"]})
    assert got["id"] == graph["decision"] and got["kind"] == "decision"


async def test_search_entities_finds_every_kind(pool, empty_token, graph):
    found = await _ok(pool, empty_token, "search_entities",
                      {"query": MARKER, "rerank": False})
    ids = {hit["node"]["id"] for hit in found["hits"]}
    assert graph["decision"] in ids, found


async def test_context_load_lists_every_kind(pool, empty_token, graph):
    loaded = await _ok(pool, empty_token, "context_load", {"context": "dev"})
    ids = {node["id"] for node in loaded["nodes"]}
    assert graph["decision"] in ids, loaded
    assert loaded["total_active"] >= 2


async def test_get_related_reads_source_and_peers(pool, empty_token, graph):
    from_decision = await _ok(pool, empty_token, "get_related", {"id": graph["decision"]})
    assert [e["peer"]["id"] for e in from_decision["edges"]] == [graph["note"]]
    from_note = await _ok(pool, empty_token, "get_related", {"id": graph["note"]})
    assert [e["peer"]["id"] for e in from_note["edges"]] == [graph["decision"]]


async def test_list_entities_lists_every_kind(pool, empty_token, graph):
    listed = await _ok(pool, empty_token, "list_entities", {})
    ids = {entity["id"] for entity in listed["entities"]}
    assert {graph["decision"], graph["note"]} <= ids, listed


# ---------------------------------------------------------------------------
# Write paths
# ---------------------------------------------------------------------------


async def test_save_entity_links_to_every_kind(pool, empty_token, graph):
    saved = await _ok(pool, empty_token, "save_entity", {
        "title": "linked from an empty scope", "context": "dev", "kind": "note",
        "related": [{"to_id": graph["decision"], "relation": "relates_to"}]})
    assert [e["dst_id"] for e in saved["edges"]] == [graph["decision"]]


async def test_update_link_archive_every_kind(pool, empty_token, graph):
    updated = await _ok(pool, empty_token, "update_entity", {
        "id": graph["decision"], "expected_version": 1, "body": "edited"})
    assert updated["node"]["version"] == 2
    linked = await _ok(pool, empty_token, "link_entities", {
        "src_id": graph["decision"], "dst_id": graph["note"],
        "label": "mentions", "context": "dev"})
    await _ok(pool, empty_token, "unlink_entity", {"edge_id": linked["edge"]["id"]})
    archived = await _ok(pool, empty_token, "archive_entity", {
        "id": graph["decision"], "expected_version": 2})
    assert archived["status"] == "archived"
