"""No existence oracle on write paths (task 06abbce9, M1).

A token that touches a node or edge it cannot read — foreign context, or a
secret without admin — gets exactly the answer of a missing id. Before,
update/archive/unlink said permission_denied and named the context, or
"admin permission required" for a secret, which confirmed that the id
exists. The node stays untouched either way.
"""
from __future__ import annotations

import uuid

import pytest

from _az_helpers import bot_and_admin, node_row, save, user_with_token
from _mcp_helpers import call_ok, call_tool

GHOST = "00000000-0000-7000-8000-000000000000"


def _shape(payload: dict, real_id: str) -> tuple:
    err = payload["error"]
    return err["code"], err["domain_code"], err["message"].replace(real_id, "<id>")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    ("update_entity", {"expected_version": 1, "body": "x"}),
    ("archive_entity", {"expected_version": 1}),
])
async def test_foreign_context_node_answers_like_a_missing_one(pool, tool, args):
    _, bot, _, admin = await bot_and_admin(pool)          # bot sees only 'dev'
    node = await save(pool, admin, kind="note", title="private", context="privat")
    hidden = await call_tool(pool, bot, tool, {"id": node["id"], **args})
    missing = await call_tool(pool, bot, tool, {"id": GHOST, **args})
    assert _shape(hidden, node["id"]) == _shape(missing, GHOST)
    assert hidden["error"]["domain_code"] == "not_found"
    assert "privat" not in hidden["error"]["message"]
    row = await node_row(pool, node["id"])
    assert (row["version"], row["status"]) == (1, "active")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    ("update_entity", {"expected_version": 1, "body": "x"}),
    ("archive_entity", {"expected_version": 1}),
])
async def test_secret_answers_like_a_missing_node_for_a_non_admin_token(pool, tool, args):
    _, writer = await user_with_token(pool, admin=False)  # unrestricted write, no admin
    admin_token = await _admin_scoped_token(pool)
    secret = await save(pool, admin_token, kind="secret", title="api key", context="dev")
    hidden = await call_tool(pool, writer, tool, {"id": secret["id"], **args})
    missing = await call_tool(pool, writer, tool, {"id": GHOST, **args})
    assert _shape(hidden, secret["id"]) == _shape(missing, GHOST)
    assert "admin" not in hidden["error"]["message"]
    row = await node_row(pool, secret["id"])
    assert (row["version"], row["status"]) == (1, "active")


@pytest.mark.asyncio
async def test_unlink_of_a_foreign_context_edge_answers_like_a_missing_edge(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    a = await save(pool, admin, kind="note", title="a", context="privat")
    b = await save(pool, admin, kind="note", title="b", context="privat")
    edge = (await call_ok(pool, admin, "link_entities",
                          {"src_id": a["id"], "dst_id": b["id"], "label": "mentions",
                           "context": "privat"}))
    edge_id = edge["edge"]["id"]
    hidden = await call_tool(pool, bot, "unlink_entity", {"edge_id": edge_id})
    missing = await call_tool(pool, bot, "unlink_entity", {"edge_id": GHOST})
    assert _shape(hidden, edge_id) == _shape(missing, GHOST)
    assert "privat" not in hidden["error"]["message"]


async def _admin_scoped_token(pool) -> str:
    """A pt_ token with admin permission (secrets need it to be written)."""
    from ocellio.auth.scope import Scope
    from ocellio.auth.tokens import generate_personal_token, hash_token
    from ocellio.auth.users import create_personal_token, create_user
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name=f"root-{uuid.uuid4().hex[:6]}", is_admin=True)
        await create_personal_token(conn, user_id=user["id"], token_hash=hash_token(plaintext),
                                    scope=Scope(permission="admin"), label="admin")
    return plaintext
