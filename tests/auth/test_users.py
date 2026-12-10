"""
Integration tests for ocellio.auth.users — users + personal_tokens repo.
Requires a real Postgres (testcontainers, via the shared `pool` fixture).
Each test gets a clean-migrated DB (conftest drops + remigrates schema).
"""
import asyncio

import pytest
import pytest_asyncio

from ocellio.auth.users import (
    create_personal_token,
    create_user,
    find_active_personal_token_by_hash,
    find_user,
)
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.scope import Scope


# ---------------------------------------------------------------------------
# create_user / find_user
# ---------------------------------------------------------------------------


class TestCreateUser:
    @pytest.mark.asyncio
    async def test_returns_dict_with_id(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Alice", is_admin=False)
        assert "id" in user
        assert isinstance(user["id"], str)
        assert len(user["id"]) > 0

    @pytest.mark.asyncio
    async def test_name_stored(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Bob", is_admin=False)
        assert user["name"] == "Bob"

    @pytest.mark.asyncio
    async def test_is_admin_false(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Regular", is_admin=False)
        assert user["is_admin"] is False

    @pytest.mark.asyncio
    async def test_is_admin_true(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Admin", is_admin=True)
        assert user["is_admin"] is True

    @pytest.mark.asyncio
    async def test_is_active_defaults_true(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Active", is_admin=False)
        assert user["is_active"] is True

    @pytest.mark.asyncio
    async def test_two_users_get_different_ids(self, pool):
        async with pool.acquire() as conn:
            u1 = await create_user(conn, name="User1", is_admin=False)
            u2 = await create_user(conn, name="User2", is_admin=False)
        assert u1["id"] != u2["id"]

    @pytest.mark.asyncio
    async def test_email_auto_generated_or_provided(self, pool):
        """create_user generates a unique email if none is given."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="NoEmail", is_admin=False)
        # The email field must be a non-empty string (uniqueness enforced by DB).
        assert isinstance(user["email"], str)
        assert len(user["email"]) > 0

    @pytest.mark.asyncio
    async def test_email_can_be_provided(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(
                conn, name="WithEmail", is_admin=False, email="test@example.com"
            )
        assert user["email"] == "test@example.com"


class TestFindUser:
    @pytest.mark.asyncio
    async def test_find_existing_user(self, pool):
        async with pool.acquire() as conn:
            created = await create_user(conn, name="FindMe", is_admin=False)
            found = await find_user(conn, created["id"])
        assert found is not None
        assert found["id"] == created["id"]
        assert found["name"] == "FindMe"

    @pytest.mark.asyncio
    async def test_find_nonexistent_returns_none(self, pool):
        async with pool.acquire() as conn:
            result = await find_user(conn, "00000000-0000-0000-0000-000000000000")
        assert result is None

    @pytest.mark.asyncio
    async def test_find_returns_all_fields(self, pool):
        async with pool.acquire() as conn:
            created = await create_user(conn, name="FullFields", is_admin=True)
            found = await find_user(conn, created["id"])
        assert found is not None
        assert found["name"] == "FullFields"
        assert found["is_admin"] is True
        assert found["is_active"] is True
        assert "email" in found
        assert "created_at" in found


# ---------------------------------------------------------------------------
# create_personal_token
# ---------------------------------------------------------------------------


class TestCreatePersonalToken:
    @pytest.mark.asyncio
    async def test_returns_dict_with_id(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Tokenized", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )
        assert "id" in row
        assert isinstance(row["id"], str)

    @pytest.mark.asyncio
    async def test_hash_stored_not_plaintext(self, pool):
        """Only the hash lands in the DB, never the plaintext."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="HashOnly", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="read"),
            )
            # Verify DB row has the hash, not the plaintext
            db_row = await conn.fetchrow(
                "SELECT token_hash FROM personal_tokens WHERE id = $1::uuid",
                row["id"],
            )
        assert db_row["token_hash"] == token_hash_val
        assert db_row["token_hash"] != token_plain

    @pytest.mark.asyncio
    async def test_scope_permission_stored(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ScopePerm", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="admin"),
            )
        assert row["scope_permission"] == "admin"

    @pytest.mark.asyncio
    async def test_scope_contexts_stored(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="CtxToken", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write", contexts=["proj-a", "proj-b"]),
            )
        assert row["scope_contexts"] == ["proj-a", "proj-b"]

    @pytest.mark.asyncio
    async def test_scope_kinds_stored(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="KindToken", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="read", kinds=["note", "concept"]),
            )
        assert row["scope_kinds"] == ["note", "concept"]

    @pytest.mark.asyncio
    async def test_null_contexts_stored(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="NullCtx", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write", contexts=None),
            )
        assert row["scope_contexts"] is None

    @pytest.mark.asyncio
    async def test_label_optional(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="LabelTest", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write"),
                label="my-agent-token",
            )
        assert row["label"] == "my-agent-token"

    @pytest.mark.asyncio
    async def test_label_defaults_none(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="NoLabel", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write"),
            )
        assert row["label"] is None

    @pytest.mark.asyncio
    async def test_not_revoked_on_creation(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="NotRevoked", is_admin=False)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=hash_token(generate_personal_token()),
                scope=Scope(permission="write"),
            )
        assert row["revoked_at"] is None


# ---------------------------------------------------------------------------
# find_active_personal_token_by_hash
# ---------------------------------------------------------------------------


class TestFindActivePersonalTokenByHash:
    @pytest.mark.asyncio
    async def test_finds_active_token(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ActiveUser", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )
        # Separate connection to simulate real lookup
        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is not None
        assert result["token_hash"] == token_hash_val
        assert result["user_id"] == user["id"]

    @pytest.mark.asyncio
    async def test_returns_none_for_unknown_hash(self, pool):
        fake_hash = hash_token("pt_" + "x" * 32)
        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, fake_hash)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_revoked_token(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Revoked", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )
            # Revoke the token
            await conn.execute(
                "UPDATE personal_tokens SET revoked_at = now() WHERE id = $1::uuid",
                row["id"],
            )
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_expired_token(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Expired", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )
            # Expire the token in the past
            await conn.execute(
                "UPDATE personal_tokens SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE id = $1::uuid",
                row["id"],
            )
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is None

    @pytest.mark.asyncio
    async def test_updates_last_used_at(self, pool):
        """Active lookup must touch last_used_at (AUTH-4: atomic lookup+touch)."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Touched", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )
            assert row["last_used_at"] is None

        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
            assert result is not None
            assert result["last_used_at"] is not None

    @pytest.mark.asyncio
    async def test_scope_reconstructed(self, pool):
        """The returned row must contain enough data to reconstruct a Scope."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ScopeCheck", is_admin=True)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(
                    permission="admin",
                    contexts=["ctx-1"],
                    kinds=["note"],
                ),
            )

        async with pool.acquire() as conn:
            row = await find_active_personal_token_by_hash(conn, token_hash_val)

        assert row is not None
        assert row["scope_permission"] == "admin"
        assert row["scope_contexts"] == ["ctx-1"]
        assert row["scope_kinds"] == ["note"]

    @pytest.mark.asyncio
    async def test_admin_scope_of_non_admin_user_reads_as_write(self, pool):
        """AO1: the role caps the stored token scope (ADR-AO §3.2)."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="NoAdmin", is_admin=False)
            token_hash_val = hash_token(generate_personal_token())
            await create_personal_token(conn, user_id=user["id"], token_hash=token_hash_val,
                                        scope=Scope(permission="admin"))
            row = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert row["scope_permission"] == "write"

    @pytest.mark.asyncio
    async def test_find_token_not_expired_when_expires_at_null(self, pool):
        """A token with expires_at = NULL is never expired (permanent token)."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="Permanent", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="read"),
            )

        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is not None

    @pytest.mark.asyncio
    async def test_lookup_is_atomic_updates_last_used_at(self, pool):
        """
        Concurrent lookups for the same valid token must ALL succeed (no
        SKIP LOCKED spurious None), and last_used_at must be set afterwards.
        """
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ConcurrentUser", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )

        async def lookup():
            async with pool.acquire() as conn:
                return await find_active_personal_token_by_hash(conn, token_hash_val)

        results = await asyncio.gather(*[lookup() for _ in range(5)])
        # All five lookups must succeed — none should return None.
        assert all(r is not None for r in results), (
            "Expected all concurrent lookups to return a row; "
            f"got: {results}"
        )
        # last_used_at must be set (verify via a final re-SELECT)
        async with pool.acquire() as conn:
            db_row = await conn.fetchrow(
                "SELECT last_used_at FROM personal_tokens WHERE token_hash = $1",
                token_hash_val,
            )
        assert db_row is not None
        assert db_row["last_used_at"] is not None

    @pytest.mark.asyncio
    async def test_concurrent_same_token_both_resolve(self, pool):
        """
        Regression test for the SKIP LOCKED spurious-401 bug.

        Five coroutines, each with their own pool connection, all look up
        the same valid token concurrently.  All must return a non-None
        AuthContext with the correct user_id — none may be spuriously
        rejected.
        """
        from ocellio.auth.resolve import resolve_scope_from_token

        async with pool.acquire() as conn:
            user = await create_user(conn, name="RaceUser", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )

        async def resolve():
            async with pool.acquire() as conn:
                return await resolve_scope_from_token(conn, token_plain)

        results = await asyncio.gather(*[resolve() for _ in range(5)])
        assert all(r is not None for r in results), (
            "Spurious None in concurrent resolve — SKIP LOCKED regression: "
            f"{results}"
        )
        assert all(r.user_id == user["id"] for r in results)

    @pytest.mark.asyncio
    async def test_deactivated_user_token_rejected(self, pool):
        """
        Tokens belonging to a deactivated user (is_active=false) must be
        rejected: both find_active_personal_token_by_hash and
        resolve_scope_from_token must return None.
        """
        from ocellio.auth.resolve import resolve_scope_from_token

        async with pool.acquire() as conn:
            user = await create_user(conn, name="SoonInactive", is_admin=False)
            token_plain = generate_personal_token()
            token_hash_val = hash_token(token_plain)
            await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=token_hash_val,
                scope=Scope(permission="write"),
            )

        # Confirm token resolves while user is still active.
        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is not None, "Token should resolve when user is active"

        # Deactivate the user.
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET is_active = false WHERE id = $1::uuid",
                user["id"],
            )

        # Both low-level lookup and high-level resolver must now return None.
        async with pool.acquire() as conn:
            result = await find_active_personal_token_by_hash(conn, token_hash_val)
        assert result is None, (
            "find_active_personal_token_by_hash must return None for deactivated user"
        )

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, token_plain)
        assert auth is None, (
            "resolve_scope_from_token must return None for deactivated user"
        )
