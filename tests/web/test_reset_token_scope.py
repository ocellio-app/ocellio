"""a48, task 06abd441: the admin token reset never widens a user's access.

Before a48 the reset minted an unrestricted write/admin token without expiry,
whatever the user held before, so resetting a bot's context-bound token turned
it into full access. Now the fresh token copies permission, contexts, kinds and
lifetime of the user's web token (newest non-revoked unrestricted one), or
of their newest token if they have none; only a user without any token keeps
the old default (tests/web/test_w3.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token


async def _give_token(pool, user_id: str, scope: Scope, expires_at=None) -> None:
    async with pool.acquire() as conn:
        await create_personal_token(conn, user_id=user_id,
                                    token_hash=hash_token(generate_personal_token()),
                                    scope=scope, label="old", expires_at=expires_at)


async def _reset(client_factory, mint_session, admin: str, target: str) -> None:
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{target}/reset-token", data={"csrf_token": "t"})
    assert r.status_code == 303


async def _active(pool, user_id: str):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT scope_permission, scope_contexts, scope_kinds, created_at, "
            "expires_at, label FROM personal_tokens "
            "WHERE user_id = $1::uuid AND revoked_at IS NULL", user_id)
    assert len(rows) == 1, rows
    return rows[0]


@pytest.mark.asyncio
async def test_reset_keeps_scope_and_lifetime_of_last_token(
        pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    bot = await seed_user(is_admin=False)
    await _give_token(pool, bot, Scope(permission="write", contexts=["dev"],
                                       kinds=["task", "fact"]),
                      expires_at=datetime.now(timezone.utc) + timedelta(days=30))
    await _reset(client_factory, mint_session, admin, bot)
    row = await _active(pool, bot)
    assert row["label"] == "reset"
    assert row["scope_permission"] == "write"
    assert list(row["scope_contexts"]) == ["dev"]
    assert sorted(row["scope_kinds"]) == ["fact", "task"]
    assert row["expires_at"] is not None
    lifetime = row["expires_at"] - row["created_at"]
    assert abs(lifetime - timedelta(days=30)) < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_reset_keeps_read_permission(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    reader = await seed_user(is_admin=False)
    await _give_token(pool, reader, Scope(permission="read"))
    await _reset(client_factory, mint_session, admin, reader)
    row = await _active(pool, reader)
    assert row["scope_permission"] == "read"
    assert row["scope_contexts"] is None and row["scope_kinds"] is None
    assert row["expires_at"] is None


@pytest.mark.asyncio
async def test_reset_downgrades_admin_scope_of_a_non_admin(
        pool, client_factory, seed_user, mint_session):
    """An admin-scoped token needs the Admin role (rule of the /users form):
    a user who lost the role gets write, never admin."""
    admin = await seed_user(is_admin=True)
    demoted = await seed_user(is_admin=False)
    await _give_token(pool, demoted, Scope(permission="admin"))
    await _reset(client_factory, mint_session, admin, demoted)
    assert (await _active(pool, demoted))["scope_permission"] == "write"


@pytest.mark.asyncio
async def test_reset_prefers_the_users_web_token(pool, client_factory, seed_user,
                                                 mint_session):
    """A person who also minted an agent token gets their sign-in token back,
    not the newer agent frame (pre-merge review a48) — still nothing wider
    than an active token they hold."""
    admin = await seed_user(is_admin=True)
    user = await seed_user(is_admin=False)
    await _give_token(pool, user, Scope(permission="write"))
    await _give_token(pool, user, Scope(permission="write", contexts=["dev"]))
    await _make_older(pool, user)
    await _reset(client_factory, mint_session, admin, user)
    row = await _active(pool, user)
    assert row["scope_permission"] == "write"
    assert row["scope_contexts"] is None and row["scope_kinds"] is None


@pytest.mark.asyncio
async def test_reset_skips_a_revoked_web_token(pool, client_factory, seed_user,
                                               mint_session):
    """A revoked web token stays gone: the reset falls back to the newest
    token, so taking web access away is not undone by a reset."""
    admin = await seed_user(is_admin=True)
    user = await seed_user(is_admin=False)
    await _give_token(pool, user, Scope(permission="write"))
    await _give_token(pool, user, Scope(permission="write", contexts=["dev"]))
    await _make_older(pool, user)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET revoked_at = now() "
            "WHERE user_id = $1::uuid AND scope_contexts IS NULL", user)
    await _reset(client_factory, mint_session, admin, user)
    row = await _active(pool, user)
    assert list(row["scope_contexts"]) == ["dev"]


async def _make_older(pool, user_id: str) -> None:
    """Age the unrestricted token so the order is explicit, not timing-bound."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET created_at = now() - interval '1 day' "
            "WHERE user_id = $1::uuid AND scope_contexts IS NULL", user_id)


@pytest.mark.asyncio
async def test_users_page_explains_mcp_only_tokens(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/users")
    assert page.status_code == 200
    assert "works over MCP only and cannot sign in to the web" in page.text
    assert "never widens access" in page.text
