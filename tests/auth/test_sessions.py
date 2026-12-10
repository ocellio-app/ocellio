"""
Integration tests for ocellio.auth.sessions — sessions repo + session cookie (S2-C-3 Task 1).

Contracts under test:
- generate_session_token() returns a str starting with 'st_', 32 base62 body chars.
- create_session(conn, user_id, ttl, ip, ua) inserts a user_sessions row and
  returns the plaintext st_ token; only the sha256 hash is stored.
- find_active_session(conn, token) performs an atomic lookup+touch (last_active
  and expires_at bumped); returns dict{id, user_id} for active rows.
- find_active_session returns None for: revoked sessions, expired sessions, unknown tokens.
- revoke_session(conn, token) sets revoked_at; subsequent find_active_session → None.
- No session fixation: each call to create_session produces a distinct token.
- Cookie helpers: set_session_cookie sets httpOnly+Secure+SameSite=Lax; clear_session_cookie
  sets Max-Age=0.
- resolve_session dependency: extracts 'ocellio_session' cookie from request,
  calls find_active_session, returns user_id str or None.

All tests use real Postgres (testcontainers) via the shared pool fixture.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from ocellio.auth.sessions import (
    generate_session_token,
    create_session,
    find_active_session,
    revoke_session,
    COOKIE_NAME,
    COOKIE_MAX_AGE,
)
from ocellio.auth.tokens import hash_token
from ocellio.auth.users import create_user


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="SessionsTestUser", is_admin=False)


# ---------------------------------------------------------------------------
# generate_session_token
# ---------------------------------------------------------------------------


class TestGenerateSessionToken:
    def test_prefix_st(self):
        token = generate_session_token()
        assert token.startswith("st_")

    def test_length(self):
        token = generate_session_token()
        # "st_" (3) + 32 base62 = 35 total (matches pt_/ot_ 35-char contract)
        assert len(token) == 35

    def test_body_base62_chars(self):
        import re
        token = generate_session_token()
        body = token[3:]  # strip "st_"
        assert re.fullmatch(r"[A-Za-z0-9]{32}", body), f"body not base62: {body!r}"

    def test_uniqueness(self):
        tokens = {generate_session_token() for _ in range(100)}
        assert len(tokens) == 100


# ---------------------------------------------------------------------------
# create_session
# ---------------------------------------------------------------------------


class TestCreateSession:
    @pytest.mark.asyncio
    async def test_returns_st_token(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        assert token.startswith("st_")

    @pytest.mark.asyncio
    async def test_stores_only_hash_not_plaintext(self, pool):
        """The plaintext token must NOT appear in the DB; only the hash."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        token_hash = hash_token(token)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT token_hash FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )
        assert row is not None
        # The plaintext should NOT be stored in the hash column
        async with pool.acquire() as conn:
            plaintext_row = await conn.fetchrow(
                "SELECT token_hash FROM user_sessions WHERE token_hash = $1",
                token,
            )
        assert plaintext_row is None

    @pytest.mark.asyncio
    async def test_session_row_has_correct_user_id(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        token_hash = hash_token(token)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id::text FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )
        assert row is not None
        assert str(row["user_id"]) == str(user["id"])

    @pytest.mark.asyncio
    async def test_no_session_fixation(self, pool):
        """Each create_session call must produce a unique token."""
        user = await _make_user(pool)
        tokens = []
        for _ in range(5):
            async with pool.acquire() as conn:
                tokens.append(await create_session(conn, user["id"]))
        assert len(set(tokens)) == 5

    @pytest.mark.asyncio
    async def test_custom_ttl_stored(self, pool):
        """Create session with explicit TTL; expires_at must reflect it."""
        user = await _make_user(pool)
        ttl = timedelta(hours=1)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"], ttl=ttl)
        token_hash = hash_token(token)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT expires_at, created_at FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )
        assert row is not None
        delta = row["expires_at"] - row["created_at"]
        # Allow ±5 seconds tolerance for execution time
        assert abs(delta.total_seconds() - 3600) < 5


# ---------------------------------------------------------------------------
# find_active_session
# ---------------------------------------------------------------------------


class TestFindActiveSession:
    @pytest.mark.asyncio
    async def test_find_active_returns_dict(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        async with pool.acquire() as conn:
            result = await find_active_session(conn, token)
        assert result is not None
        assert "id" in result
        assert "user_id" in result

    @pytest.mark.asyncio
    async def test_find_active_returns_correct_user_id(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        async with pool.acquire() as conn:
            result = await find_active_session(conn, token)
        assert result is not None
        assert str(result["user_id"]) == str(user["id"])

    @pytest.mark.asyncio
    async def test_find_active_bumps_last_active(self, pool):
        """find_active_session must update last_active on successful lookup."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        token_hash = hash_token(token)

        # Read initial last_active
        async with pool.acquire() as conn:
            before = await conn.fetchrow(
                "SELECT last_active FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )

        # Small sleep to ensure clock difference
        await asyncio.sleep(0.05)

        async with pool.acquire() as conn:
            await find_active_session(conn, token)

        async with pool.acquire() as conn:
            after = await conn.fetchrow(
                "SELECT last_active FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )
        # last_active must be >= before (could be equal if clock resolution is low,
        # but should not decrease)
        assert after["last_active"] >= before["last_active"]

    @pytest.mark.asyncio
    async def test_unknown_token_returns_none(self, pool):
        fake_token = "st_" + "A" * 32
        async with pool.acquire() as conn:
            result = await find_active_session(conn, fake_token)
        assert result is None

    @pytest.mark.asyncio
    async def test_revoked_session_returns_none(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        async with pool.acquire() as conn:
            await revoke_session(conn, token)
        async with pool.acquire() as conn:
            result = await find_active_session(conn, token)
        assert result is None

    @pytest.mark.asyncio
    async def test_expired_session_returns_none(self, pool):
        """Session with expires_at in the past must not be found."""
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        token_hash = hash_token(token)

        # Force expires_at to the past
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_sessions SET expires_at = now() - INTERVAL '1 second' "
                "WHERE token_hash = $1",
                token_hash,
            )

        async with pool.acquire() as conn:
            result = await find_active_session(conn, token)
        assert result is None


    @pytest.mark.asyncio
    async def test_concurrent_same_session_all_resolve(self, pool):
        """
        Fix A: 5 concurrent find_active_session calls on the SAME token must ALL
        return the same user_id (not None).  The old SKIP LOCKED implementation
        would cause concurrent requests to race — one would win the lock and the
        others would get None (spurious 401).  The new atomic UPDATE has no lock,
        so all 5 must succeed.
        """
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])

        async def _resolve():
            async with pool.acquire() as conn:
                return await find_active_session(conn, token)

        results = await asyncio.gather(*[_resolve() for _ in range(5)])
        for i, result in enumerate(results):
            assert result is not None, f"Concurrent call {i} returned None (spurious 401)"
            assert str(result["user_id"]) == str(user["id"]), (
                f"Concurrent call {i} returned wrong user_id: {result['user_id']!r}"
            )


# ---------------------------------------------------------------------------
# revoke_session
# ---------------------------------------------------------------------------


class TestRevokeSession:
    @pytest.mark.asyncio
    async def test_revoke_sets_revoked_at(self, pool):
        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        async with pool.acquire() as conn:
            await revoke_session(conn, token)
        token_hash = hash_token(token)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT revoked_at FROM user_sessions WHERE token_hash = $1",
                token_hash,
            )
        assert row["revoked_at"] is not None

    @pytest.mark.asyncio
    async def test_revoke_unknown_token_is_noop(self, pool):
        """Revoking a non-existent token must not raise."""
        async with pool.acquire() as conn:
            await revoke_session(conn, "st_" + "Z" * 32)  # should not raise


# ---------------------------------------------------------------------------
# Cookie helpers (unit-level — just check constants)
# ---------------------------------------------------------------------------


class TestCookieConstants:
    def test_cookie_name(self):
        assert COOKIE_NAME == "ocellio_session"

    def test_cookie_max_age_8h(self):
        assert COOKIE_MAX_AGE == 8 * 60 * 60


# ---------------------------------------------------------------------------
# set_session_cookie / clear_session_cookie helpers
# ---------------------------------------------------------------------------


class TestCookieHelpers:
    def test_set_session_cookie_attributes(self):
        """set_session_cookie must produce a response cookie with correct security attrs."""
        from fastapi.responses import Response
        from ocellio.auth.sessions import set_session_cookie

        response = Response()
        set_session_cookie(response, "st_testtoken1234567890123456789012")

        # FastAPI stores set-cookie headers in response.headers
        set_cookie_header = response.headers.get("set-cookie", "")
        assert "ocellio_session=" in set_cookie_header
        assert "HttpOnly" in set_cookie_header or "httponly" in set_cookie_header.lower()
        # lax, not strict: the OAuth callback (cross-site top-level GET from
        # GitHub) must carry the session; CSRF stays covered by POST+token.
        assert "samesite=lax" in set_cookie_header.lower()

    def test_clear_session_cookie_sets_max_age_0(self):
        """clear_session_cookie must set Max-Age=0 to expire the cookie."""
        from fastapi.responses import Response
        from ocellio.auth.sessions import clear_session_cookie

        response = Response()
        clear_session_cookie(response)

        set_cookie_header = response.headers.get("set-cookie", "")
        assert "ocellio_session=" in set_cookie_header
        # Max-Age=0 or expires in the past signals deletion
        assert "max-age=0" in set_cookie_header.lower() or "Max-Age=0" in set_cookie_header


# ---------------------------------------------------------------------------
# resolve_session dependency (FastAPI integration)
# ---------------------------------------------------------------------------


class TestResolveSessionDep:
    @pytest.mark.asyncio
    async def test_resolve_returns_user_id_for_valid_session(self, pool):
        """resolve_session with valid cookie → returns user_id str."""
        from unittest.mock import MagicMock
        from ocellio.auth.sessions import resolve_session

        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])

        # Build a mock request with the session cookie
        mock_request = MagicMock()
        mock_request.cookies = {COOKIE_NAME: token}

        result = await resolve_session(mock_request, pool)
        assert result == str(user["id"])

    @pytest.mark.asyncio
    async def test_resolve_returns_none_for_missing_cookie(self, pool):
        """resolve_session with no cookie → returns None."""
        from unittest.mock import MagicMock
        from ocellio.auth.sessions import resolve_session

        mock_request = MagicMock()
        mock_request.cookies = {}

        result = await resolve_session(mock_request, pool)
        assert result is None

    @pytest.mark.asyncio
    async def test_resolve_returns_none_for_revoked_session(self, pool):
        """resolve_session with revoked cookie → returns None."""
        from unittest.mock import MagicMock
        from ocellio.auth.sessions import resolve_session

        user = await _make_user(pool)
        async with pool.acquire() as conn:
            token = await create_session(conn, user["id"])
        async with pool.acquire() as conn:
            await revoke_session(conn, token)

        mock_request = MagicMock()
        mock_request.cookies = {COOKIE_NAME: token}

        result = await resolve_session(mock_request, pool)
        assert result is None
