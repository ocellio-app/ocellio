"""
Integration tests for ocellio.auth.bootstrap.ensure_admin.

Strict TDD: these tests must FAIL before the implementation is written.

Contract (locked auth contracts):
- ensure_admin(pool, admin_token_hash) creates an admin user + personal_tokens
  row when zero users exist; is idempotent (no-op) if users already exist.
- The created token row uses permission='admin', contexts=None, kinds=None
  (no restriction).
- The token must be resolvable: resolve_scope_from_token returns an AuthContext
  with scope.permission='admin' and user_id == actor_id.
- Second call: no new rows created; existing rows unchanged.
- The admin_token_hash is stored as-is (caller passes a pre-computed SHA-256
  hex digest); the function does NOT hash it again.
"""
from __future__ import annotations

import pytest
import asyncpg

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.tokens import generate_personal_token, hash_token


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _user_count(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT COUNT(*) AS cnt FROM users")
    return row["cnt"]  # type: ignore[index]


async def _pt_count(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT COUNT(*) AS cnt FROM personal_tokens")
    return row["cnt"]  # type: ignore[index]


# ---------------------------------------------------------------------------
# First-call behaviour (zero users → create admin)
# ---------------------------------------------------------------------------


class TestEnsureAdminFirstCall:
    @pytest.mark.asyncio
    async def test_creates_one_user(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        assert await _user_count(pool) == 1

    @pytest.mark.asyncio
    async def test_creates_one_personal_token(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        assert await _pt_count(pool) == 1

    @pytest.mark.asyncio
    async def test_user_is_admin(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT is_admin FROM users LIMIT 1")
        assert row["is_admin"] is True

    @pytest.mark.asyncio
    async def test_token_permission_is_admin(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_permission FROM personal_tokens LIMIT 1"
            )
        assert row["scope_permission"] == "admin"

    @pytest.mark.asyncio
    async def test_token_contexts_null(self, pool):
        """No context restriction — unrestricted admin token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_contexts FROM personal_tokens LIMIT 1"
            )
        assert row["scope_contexts"] is None

    @pytest.mark.asyncio
    async def test_token_kinds_null(self, pool):
        """No kind restriction — unrestricted admin token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_kinds FROM personal_tokens LIMIT 1"
            )
        assert row["scope_kinds"] is None

    @pytest.mark.asyncio
    async def test_stored_hash_matches_provided_hash(self, pool):
        """ensure_admin stores the hash exactly as given; it must NOT re-hash."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT token_hash FROM personal_tokens LIMIT 1"
            )
        assert row["token_hash"] == token_hash

    @pytest.mark.asyncio
    async def test_token_is_resolvable(self, pool):
        """The created token must resolve to an AuthContext via resolve_scope_from_token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.permission == "admin"
        assert auth.token_kind == "pt"

    @pytest.mark.asyncio
    async def test_actor_id_equals_user_id(self, pool):
        """actor_id must equal user_id for the bootstrapped admin token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.actor_id == auth.user_id

    @pytest.mark.asyncio
    async def test_scope_contexts_unrestricted(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.contexts is None

    @pytest.mark.asyncio
    async def test_scope_kinds_unrestricted(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.kinds is None


# ---------------------------------------------------------------------------
# Idempotency (users already exist → no-op)
# ---------------------------------------------------------------------------


class TestEnsureAdminIdempotency:
    @pytest.mark.asyncio
    async def test_second_call_is_noop_user_count_unchanged(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        # Call again with a different hash — should not create a second user/token
        plaintext2 = generate_personal_token()
        token_hash2 = hash_token(plaintext2)
        await ensure_admin(pool, token_hash2)
        assert await _user_count(pool) == 1

    @pytest.mark.asyncio
    async def test_second_call_is_noop_pt_count_unchanged(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        plaintext2 = generate_personal_token()
        token_hash2 = hash_token(plaintext2)
        await ensure_admin(pool, token_hash2)
        assert await _pt_count(pool) == 1

    @pytest.mark.asyncio
    async def test_second_call_does_not_raise(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        # Should not raise
        await ensure_admin(pool, token_hash)

    @pytest.mark.asyncio
    async def test_original_token_still_resolvable_after_second_call(self, pool):
        """The first admin token must still work after the second (no-op) call."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        plaintext2 = generate_personal_token()
        token_hash2 = hash_token(plaintext2)
        await ensure_admin(pool, token_hash2)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.permission == "admin"

    @pytest.mark.asyncio
    async def test_second_token_not_resolvable_after_noop(self, pool):
        """The second call's hash is not inserted — second token is NOT resolvable."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        plaintext2 = generate_personal_token()
        token_hash2 = hash_token(plaintext2)
        await ensure_admin(pool, token_hash2)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext2)
        assert auth is None

    @pytest.mark.asyncio
    async def test_noop_when_non_admin_user_exists(self, pool):
        """
        If a non-admin user was created by other means, ensure_admin must still
        treat the DB as non-empty and do nothing (guards against privilege escalation).
        """
        from ocellio.auth.users import create_user
        async with pool.acquire() as conn:
            await create_user(conn, name="Regular", is_admin=False)

        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)

        # User count must still be 1 (the non-admin), no new row added
        assert await _user_count(pool) == 1
        # The admin token was NOT inserted (no-op)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None
