"""Users, tokens and envelopes for the ADR-AZ 06aca125 gate tests (WP-AZ1).

A bot user is a users row with is_admin=false and a write token for 'dev'.
The admin users' tokens are write-scoped on purpose: the gate asks
users.is_admin of the user behind the token, never the token's permission —
an OAuth token (ot_) never carries admin, yet an admin user writes skills
with it.
"""
from __future__ import annotations

import json
from typing import Any

from asyncpg import Pool

from ocellio.auth.oauth import create_access_token, register_client
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user

from _mcp_helpers import call_ok

SKILL_DENIED = {"error": {
    "code": -32003, "domain_code": "permission_denied",
    "message": "permission_denied: skill writes require an admin user"}}
BINDING_DENIED = {"error": {
    "code": -32003, "domain_code": "permission_denied",
    "message": "permission_denied: agent binding requires an admin user"}}


async def user_with_token(pool: Pool, *, admin: bool,
                          contexts: list[str] | None = None) -> tuple[str, str]:
    """A fresh user and a pt_ write token of it: (user_id, plaintext)."""
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="AZ admin" if admin else "AZ bot",
                                 is_admin=admin)
        await create_personal_token(
            conn, user_id=user["id"], token_hash=hash_token(plaintext),
            scope=Scope(permission="write", contexts=contexts), label="az")
    return str(user["id"]), plaintext


async def bot_and_admin(pool: Pool) -> tuple[str, str, str, str]:
    """(bot_id, bot_token, admin_id, admin_token) — the bot is limited to dev."""
    bot_id, bot = await user_with_token(pool, admin=False, contexts=["dev"])
    admin_id, admin = await user_with_token(pool, admin=True)
    return bot_id, bot, admin_id, admin


async def ot_token(pool: Pool, user_id: str, *, skill_writes: bool = False) -> str:
    """An OAuth write token (ot_) of *user_id*; skill_writes = the consent
    tick "Also allow changing skills" (AUTH-04 part 2)."""
    async with pool.acquire() as conn:
        client = await register_client(conn, client_name="az",
                                       redirect_uris=["https://example.com/cb"])
        plaintext, _ = await create_access_token(
            conn, client_id=str(client["id"]), user_id=user_id,
            scope=Scope(permission="write"), resource="https://mcp.example.com/mcp",
            skill_writes=skill_writes)
    return plaintext


async def save(pool: Pool, token: str, **args: Any) -> dict[str, Any]:
    """save_entity in 'dev' (unless args name a context) that must succeed."""
    return (await call_ok(pool, token, "save_entity", {"context": "dev", **args}))["node"]


async def patch(pool: Pool, token: str, node_id: str, version: int,
                **args: Any) -> dict[str, Any]:
    """update_entity that must succeed; returns the node."""
    payload = await call_ok(pool, token, "update_entity",
                            {"id": node_id, "expected_version": version, **args})
    return payload["node"]


async def node_row(pool: Pool, node_id: str) -> dict[str, Any]:
    """The stored row: version, status, title, body, properties (decoded)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT version, status, title, body, properties FROM nodes "
            "WHERE id = $1::uuid", node_id)
    out = dict(row)
    if isinstance(out["properties"], str):
        out["properties"] = json.loads(out["properties"])
    return out


async def set_raw_properties(pool: Pool, node_id: str, raw_json: str) -> None:
    """Store properties no writer produces (e.g. a JSON array) — SQL only."""
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = $2::jsonb WHERE id = $1::uuid",
                           node_id, raw_json)
