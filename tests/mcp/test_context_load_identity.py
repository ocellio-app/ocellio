"""Incident 06b08474: context_load.user.is_admin reports the admin *user* role
that gates skill and agent-binding writes (users.is_admin AND is_active), not
the token permission. permission carries the token's effective permission
after the user's ceiling."""
from __future__ import annotations

import pytest

from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user

from _az_helpers import SKILL_DENIED, save, user_with_token
from _mcp_helpers import call_ok, call_tool


@pytest.mark.asyncio
async def test_admin_user_with_a_write_token_is_reported_as_admin(pool):
    """The gate lets an admin user's write token write a skill, so context_load
    must not tell that caller it is no admin."""
    _, token = await user_with_token(pool, admin=True)
    payload = await call_ok(pool, token, "context_load", {"body_preview_chars": 0})
    assert payload["user"]["is_admin"] is True
    assert payload["user"]["permission"] == "write"
    node = await save(pool, token, kind="skill", title="ctx-identity-admin",
                      properties={"name": "ctx-identity-admin"})
    assert node["kind"] == "skill"


@pytest.mark.asyncio
async def test_admin_scoped_token_of_a_non_admin_user_is_not_reported_as_admin(pool):
    """An admin-scoped token of a non-admin user is clamped to write and cannot
    write skills, so context_load reports neither admin role nor admin permission."""
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="ctx bot", is_admin=False)
        await create_personal_token(conn, user_id=user["id"],
                                    token_hash=hash_token(plaintext),
                                    scope=Scope(permission="admin"), label="ctx")
    payload = await call_ok(pool, plaintext, "context_load", {"body_preview_chars": 0})
    assert payload["user"]["is_admin"] is False
    assert payload["user"]["permission"] == "write"
    assert await call_tool(pool, plaintext, "save_entity", {
        "kind": "skill", "context": "dev", "title": "x",
        "properties": {"name": "x"}}) == SKILL_DENIED
