"""OCELLIO_ADMIN_TOKEN does not open /mcp (task 06ad32b8-f988, owner 2026-11-27
"emergency key only"); the admin's own admin token does."""
from __future__ import annotations

import pytest

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.settings import settings

from _mcp_helpers import call_tool


@pytest.mark.asyncio
async def test_env_token_does_not_open_mcp(pool, monkeypatch):
    env, own = generate_personal_token(), generate_personal_token()
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(env))
    await ensure_admin(pool, hash_token(env))
    async with pool.acquire() as conn:
        uid = await conn.fetchval("SELECT id FROM users WHERE is_admin LIMIT 1")
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(own),
                                    scope=Scope(permission="admin"), label="cli")
    refused = await call_tool(pool, env, "list_entities", {})
    assert refused["error"]["domain_code"] == "auth_invalid"
    assert "error" not in await call_tool(pool, own, "list_entities", {})
