"""An idempotent replay never hands out what the token could not read.

Review probes P1/P1b/P2 (2026-09-29, reproduced on main 487987b):
append_event dedupes on a GLOBAL idempotency_key and the core returns the row
behind the matched event. save_entity and link_entities checked only the
caller's own arguments, so a write token that knew someone else's key got the
stored node (title, body, properties, context, kind) or edge back — outside
its context and kind scope, and a secret for a non-admin.

Contract under test: a replayed node or edge is returned only if the token
could read it (get_entity for a node, get_related for an edge). Otherwise the
answer is the one for a key spent on a different operation — the key is
taken, nothing about the stored object leaks, nothing is written. A token's
own replay still hits.

Kept out of test_write_tools.py (already > 700 lines); the call helpers come
from _mcp_helpers.py.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from asyncpg import Pool

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from _mcp_helpers import call_ok as _ok, call_tool as _call

HIDDEN_BODY = "HIDDEN-REPLAY-BODY"
HIDDEN_PROP = "HIDDEN-EDGE-PROP"

# (kind, context) of the hidden object: outside the kind scope, outside the
# context scope of the scoped token below.
OUTSIDE = [("decision", "dev"), ("note", "privat")]
OUTSIDE_IDS = ["kind", "context"]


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
            scope=scope, label="idempotency-scope")
    return plaintext


@pytest.fixture
async def scoped_token(pool: Pool, admin_token: str) -> str:
    """Write token for notes in dev only."""
    return await _mint(pool, Scope(permission="write", contexts=["dev"], kinds=["note"]))


@pytest.fixture
async def writer_token(pool: Pool, admin_token: str) -> str:
    """Unrestricted write token, not admin (no secrets)."""
    return await _mint(pool, Scope(permission="write", contexts=None, kinds=None))


async def _node(pool: Pool, token: str, *, kind: str = "note", context: str = "dev",
                **extra: Any) -> str:
    saved = await _ok(pool, token, "save_entity", {
        "title": f"idem {kind} {context}", "kind": kind, "context": context, **extra})
    return saved["node"]["id"]


def _masked(payload: dict[str, Any], key: str) -> dict[str, Any]:
    """The error envelope with *key* replaced, to compare two answers."""
    assert "error" in payload, f"expected an error, got: {payload}"
    error = dict(payload["error"])
    error["message"] = error["message"].replace(key, "<key>")
    return error


async def _titled(pool: Pool, title: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM nodes WHERE title = $1", title)


async def _active_edges(pool: Pool, src_id: str, dst_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id = $1::uuid AND dst_id = $2::uuid "
            "AND valid_to IS NULL", src_id, dst_id)


def _harmless(key: str) -> dict[str, Any]:
    return {"title": "harmless", "context": "dev", "kind": "note", "idempotency_key": key}


# ---------------------------------------------------------------------------
# save_entity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "context"), OUTSIDE, ids=OUTSIDE_IDS)
async def test_save_entity_replay_outside_scope_answers_like_spent_key(
        pool, admin_token, scoped_token, kind, context):
    key = f"hidden-node-{uuid.uuid4()}"
    await _node(pool, admin_token, kind=kind, context=context,
                body=HIDDEN_BODY, idempotency_key=key)
    replay = await _call(pool, scoped_token, "save_entity", _harmless(key))

    # The reference answer: a key already spent on an edge (cross-op collision).
    spent_key = f"edge-key-{uuid.uuid4()}"
    a, b = await _node(pool, admin_token), await _node(pool, admin_token)
    await _ok(pool, admin_token, "link_entities", {
        "src_id": a, "dst_id": b, "label": "relates_to", "context": "dev",
        "idempotency_key": spent_key})
    spent = await _call(pool, scoped_token, "save_entity", _harmless(spent_key))

    assert spent["error"]["domain_code"] == "invalid_operation", spent
    assert _masked(replay, key) == _masked(spent, spent_key)
    assert HIDDEN_BODY not in json.dumps(replay)
    assert await _titled(pool, "harmless") == 0


async def test_save_entity_replay_of_secret_answers_like_spent_key_for_non_admin(
        pool, admin_token, writer_token):
    key = f"secret-key-{uuid.uuid4()}"
    await _node(pool, admin_token, kind="secret", body=HIDDEN_BODY, idempotency_key=key)
    replay = await _call(pool, writer_token, "save_entity", _harmless(key))

    assert replay["error"]["domain_code"] == "invalid_operation", replay
    assert "already used for a different operation" in replay["error"]["message"]
    assert HIDDEN_BODY not in json.dumps(replay)
    assert await _titled(pool, "harmless") == 0


async def test_save_entity_own_replay_still_hits(pool, scoped_token):
    key = f"own-node-{uuid.uuid4()}"
    first = await _ok(pool, scoped_token, "save_entity", _harmless(key))
    again = await _ok(pool, scoped_token, "save_entity", _harmless(key))
    assert again["idempotent_hit"] is True
    assert again["node"]["id"] == first["node"]["id"]
    assert await _titled(pool, "harmless") == 1


# ---------------------------------------------------------------------------
# link_entities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "context"), OUTSIDE, ids=OUTSIDE_IDS)
async def test_link_entities_replay_outside_scope_answers_like_spent_key(
        pool, admin_token, scoped_token, kind, context):
    key = f"hidden-edge-{uuid.uuid4()}"
    h1 = await _node(pool, admin_token, kind=kind, context=context)
    h2 = await _node(pool, admin_token, kind=kind, context=context)
    await _ok(pool, admin_token, "link_entities", {
        "src_id": h1, "dst_id": h2, "label": "supersedes", "context": context,
        "properties": {"why": HIDDEN_PROP}, "idempotency_key": key})
    n1, n2 = await _node(pool, admin_token), await _node(pool, admin_token)
    replay = await _call(pool, scoped_token, "link_entities", {
        "src_id": n1, "dst_id": n2, "label": "relates_to", "context": "dev",
        "idempotency_key": key})

    # The reference answer: a key already spent on a node (cross-op collision).
    spent_key = f"node-key-{uuid.uuid4()}"
    await _node(pool, admin_token, idempotency_key=spent_key)
    spent = await _call(pool, scoped_token, "link_entities", {
        "src_id": n1, "dst_id": n2, "label": "relates_to", "context": "dev",
        "idempotency_key": spent_key})

    assert spent["error"]["domain_code"] == "invalid_operation", spent
    assert _masked(replay, key) == _masked(spent, spent_key)
    leaked = json.dumps(replay)
    assert HIDDEN_PROP not in leaked and h1 not in leaked and h2 not in leaked
    assert await _active_edges(pool, n1, n2) == 0


async def test_link_entities_own_replay_still_hits(pool, admin_token, scoped_token):
    n1, n2 = await _node(pool, admin_token), await _node(pool, admin_token)
    args = {"src_id": n1, "dst_id": n2, "label": "relates_to", "context": "dev",
            "idempotency_key": f"own-edge-{uuid.uuid4()}"}
    first = await _ok(pool, scoped_token, "link_entities", args)
    again = await _ok(pool, scoped_token, "link_entities", args)
    assert again["idempotent_hit"] is True
    assert again["edge"]["id"] == first["edge"]["id"]
    assert await _active_edges(pool, n1, n2) == 1
