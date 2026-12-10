"""
Integration tests for ocellio.auth.oauth — OAuth2/PKCE repository layer.

Task 2: oauth repo + scope columns.

Covers:
  - register_client (DCR, public clients only)
  - create_auth_code (stores code_hash, client, user, redirect_uri,
                       code_challenge(S256), scope, resource, expires)
  - consume_auth_code (atomic one-time UPDATE...WHERE consumed_at IS NULL
                       AND expires_at>now() RETURNING — race-free)
  - create_access_token (persists scope_permission/contexts/kinds + resource)
  - create_refresh_token
  - find_active_access_token
  - rotate_refresh (revoke old, issue new access+refresh atomically)

Locked auth contracts verified:
  - OAuth access tokens NEVER have scope_permission='admin'
  - Scope columns (scope_permission/scope_contexts/scope_kinds) propagate
    verbatim from auth code → access token (AUTH-1 fix)
  - consume_auth_code is one-time: second call returns None (race-safe)
  - Concurrent consume race: only one winner, loser gets None
  - PKCE: method must be S256; verify_pkce used at token endpoint
  - redirect_uri: exact-match, timing-safe (checked in oauth.py helpers)
  - Refresh rotation: old refresh revoked atomically; old token unusable after rotation
  - All tokens: only hashes stored, prefixes correct (ot_, or_)

Tests use real Postgres via the shared `pool` fixture (testcontainers) and
httpx.AsyncClient + ASGITransport for any FastAPI route tests.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid

import pytest

from ocellio.auth.oauth import (
    create_access_token,
    create_auth_code,
    create_refresh_token,
    consume_auth_code,
    find_active_access_token,
    register_client,
    rotate_refresh,
)
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import hash_token, generate_oauth_access_token, generate_oauth_refresh_token
from ocellio.auth.users import create_user


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_code_challenge(verifier: str) -> str:
    """Compute S256 code_challenge from verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # 43 chars, RFC 7636 example
_CHALLENGE = _make_code_challenge(_VERIFIER)
_REDIRECT = "https://example.com/callback"
_RESOURCE = "https://mcp.example.com/mcp"


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="OAuthUser", is_admin=False)


async def _make_client(pool, *, redirect_uris: list[str] | None = None) -> dict:
    async with pool.acquire() as conn:
        return await register_client(
            conn,
            client_name="Test Client",
            redirect_uris=redirect_uris or [_REDIRECT],
        )


async def _make_code(pool, client, user, *, scope: Scope | None = None) -> tuple[str, str]:
    """Returns (plaintext_code, code_hash)."""
    if scope is None:
        scope = Scope(permission="write", contexts=["ctx-a"], kinds=["note"])
    async with pool.acquire() as conn:
        plaintext, code_hash = await create_auth_code(
            conn,
            client_id=str(client["id"]),
            user_id=str(user["id"]),
            redirect_uri=_REDIRECT,
            code_challenge=_CHALLENGE,
            scope=scope,
            resource=_RESOURCE,
        )
    return plaintext, code_hash


# ---------------------------------------------------------------------------
# register_client
# ---------------------------------------------------------------------------


class TestRegisterClient:
    @pytest.mark.asyncio
    async def test_register_returns_client_dict(self, pool):
        async with pool.acquire() as conn:
            client = await register_client(
                conn,
                client_name="My App",
                redirect_uris=["https://app.example.com/cb"],
            )
        assert client is not None
        assert "client_id" in client

    @pytest.mark.asyncio
    async def test_client_id_has_client_prefix(self, pool):
        async with pool.acquire() as conn:
            client = await register_client(
                conn,
                client_name="My App",
                redirect_uris=["https://app.example.com/cb"],
            )
        assert client["client_id"].startswith("client_")

    @pytest.mark.asyncio
    async def test_token_endpoint_auth_method_is_none(self, pool):
        """DCR: public clients only — no client secret."""
        async with pool.acquire() as conn:
            client = await register_client(
                conn,
                client_name="Public Client",
                redirect_uris=["https://app.example.com/cb"],
            )
        assert client["token_endpoint_auth_method"] == "none"

    @pytest.mark.asyncio
    async def test_redirect_uris_stored(self, pool):
        uris = ["https://app.example.com/cb", "https://app.example.com/alt"]
        async with pool.acquire() as conn:
            client = await register_client(
                conn,
                client_name="Multi URI",
                redirect_uris=uris,
            )
        assert sorted(client["redirect_uris"]) == sorted(uris)

    @pytest.mark.asyncio
    async def test_grant_types_default(self, pool):
        async with pool.acquire() as conn:
            client = await register_client(
                conn,
                client_name="Defaults",
                redirect_uris=["https://example.com/cb"],
            )
        assert set(client["grant_types"]) == {"authorization_code", "refresh_token"}

    @pytest.mark.asyncio
    async def test_two_registrations_produce_distinct_client_ids(self, pool):
        async with pool.acquire() as conn:
            c1 = await register_client(conn, client_name="A", redirect_uris=["https://a.example.com/cb"])
            c2 = await register_client(conn, client_name="B", redirect_uris=["https://b.example.com/cb"])
        assert c1["client_id"] != c2["client_id"]


# ---------------------------------------------------------------------------
# create_auth_code
# ---------------------------------------------------------------------------


class TestCreateAuthCode:
    @pytest.mark.asyncio
    async def test_returns_plaintext_and_hash(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, code_hash = await _make_code(pool, client, user)
        assert plaintext.startswith("code_")
        assert len(code_hash) == 64  # sha256 hex

    @pytest.mark.asyncio
    async def test_hash_matches_plaintext(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, code_hash = await _make_code(pool, client, user)
        assert hash_token(plaintext) == code_hash

    @pytest.mark.asyncio
    async def test_code_row_stored_in_db(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        _, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row is not None

    @pytest.mark.asyncio
    async def test_scope_permission_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="read", contexts=None, kinds=None)
        _, code_hash = await _make_code(pool, client, user, scope=scope)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_permission FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["scope_permission"] == "read"

    @pytest.mark.asyncio
    async def test_scope_contexts_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", contexts=["ctx-x", "ctx-y"], kinds=None)
        _, code_hash = await _make_code(pool, client, user, scope=scope)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_contexts FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert list(row["scope_contexts"]) == ["ctx-x", "ctx-y"]

    @pytest.mark.asyncio
    async def test_scope_kinds_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", contexts=None, kinds=["note", "concept"])
        _, code_hash = await _make_code(pool, client, user, scope=scope)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_kinds FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert list(row["scope_kinds"]) == ["note", "concept"]

    @pytest.mark.asyncio
    async def test_code_challenge_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        _, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT code_challenge FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["code_challenge"] == _CHALLENGE

    @pytest.mark.asyncio
    async def test_resource_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        _, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT resource FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["resource"] == _RESOURCE

    @pytest.mark.asyncio
    async def test_consumed_at_is_null_initially(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        _, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT consumed_at FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["consumed_at"] is None


# ---------------------------------------------------------------------------
# consume_auth_code
# ---------------------------------------------------------------------------


class TestConsumeAuthCode:
    @pytest.mark.asyncio
    async def test_consume_returns_row(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, _ = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await consume_auth_code(conn, plaintext)
        assert row is not None

    @pytest.mark.asyncio
    async def test_consume_returns_correct_user_id(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, _ = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            row = await consume_auth_code(conn, plaintext)
        assert row is not None
        assert str(row["user_id"]) == str(user["id"])

    @pytest.mark.asyncio
    async def test_consume_sets_consumed_at(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            await consume_auth_code(conn, plaintext)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT consumed_at FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["consumed_at"] is not None

    @pytest.mark.asyncio
    async def test_consume_second_call_returns_none(self, pool):
        """One-time use: second consume of same code returns None."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, _ = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            first = await consume_auth_code(conn, plaintext)
        async with pool.acquire() as conn:
            second = await consume_auth_code(conn, plaintext)
        assert first is not None
        assert second is None

    @pytest.mark.asyncio
    async def test_consume_unknown_code_returns_none(self, pool):
        async with pool.acquire() as conn:
            row = await consume_auth_code(conn, "code_unknownxxxxxxxxxxxxxxxxxxxxxxxx")
        assert row is None

    @pytest.mark.asyncio
    async def test_consume_expired_code_returns_none(self, pool):
        """Expired codes must not be consumed."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, code_hash = await _make_code(pool, client, user)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE oauth_auth_codes SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE code_hash = $1",
                code_hash,
            )
        async with pool.acquire() as conn:
            row = await consume_auth_code(conn, plaintext)
        assert row is None

    @pytest.mark.asyncio
    async def test_consume_scope_fields_returned(self, pool):
        """consume_auth_code must return scope fields for propagation to access token."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="read", contexts=["ctx-a"], kinds=["note"])
        plaintext, _ = await _make_code(pool, client, user, scope=scope)
        async with pool.acquire() as conn:
            row = await consume_auth_code(conn, plaintext)
        assert row is not None
        assert row["scope_permission"] == "read"
        assert list(row["scope_contexts"]) == ["ctx-a"]
        assert list(row["scope_kinds"]) == ["note"]

    @pytest.mark.asyncio
    async def test_consume_race_only_one_winner(self, pool):
        """Concurrent consume of the same code: exactly one succeeds, rest get None."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        plaintext, _ = await _make_code(pool, client, user)

        # Launch 5 concurrent consume attempts for the same code.
        async def _consume():
            async with pool.acquire() as conn:
                return await consume_auth_code(conn, plaintext)

        results = await asyncio.gather(*[_consume() for _ in range(5)])
        wins = [r for r in results if r is not None]
        assert len(wins) == 1, f"Expected exactly 1 winner, got {len(wins)}"


# ---------------------------------------------------------------------------
# create_access_token
# ---------------------------------------------------------------------------


class TestCreateAccessToken:
    @pytest.mark.asyncio
    async def test_returns_plaintext_and_row(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", contexts=["ctx-a"], kinds=None)
        async with pool.acquire() as conn:
            plaintext, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        assert plaintext.startswith("ot_")
        assert row is not None

    @pytest.mark.asyncio
    async def test_token_hash_stored_not_plaintext(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write")
        async with pool.acquire() as conn:
            plaintext, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        # plaintext must NOT be stored
        async with pool.acquire() as conn:
            bad = await conn.fetchrow(
                "SELECT id FROM oauth_access_tokens WHERE token_hash = $1", plaintext
            )
        assert bad is None
        # hash IS stored
        async with pool.acquire() as conn:
            good = await conn.fetchrow(
                "SELECT id FROM oauth_access_tokens WHERE token_hash = $1",
                hash_token(plaintext),
            )
        assert good is not None

    @pytest.mark.asyncio
    async def test_scope_permission_propagated(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="read")
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        assert row["scope_permission"] == "read"

    @pytest.mark.asyncio
    async def test_scope_contexts_propagated(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", contexts=["ctx-1", "ctx-2"])
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        assert list(row["scope_contexts"]) == ["ctx-1", "ctx-2"]

    @pytest.mark.asyncio
    async def test_scope_kinds_propagated(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", kinds=["note", "fact"])
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        assert list(row["scope_kinds"]) == ["note", "fact"]

    @pytest.mark.asyncio
    async def test_resource_stored(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        assert row["resource"] == _RESOURCE

    @pytest.mark.asyncio
    async def test_access_token_never_admin(self, pool):
        """AUTH-1 fix: OAuth access tokens must never have scope_permission='admin'."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        # The DB CHECK constraint should prevent admin; but also verify the
        # Python function doesn't even try (it's blocked at the CHECK constraint level).
        # We test that a write-scoped token resolves correctly and the DB has no admin rows.
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        assert row["scope_permission"] in ("read", "write")

        # Security property: no admin rows in the table
        async with pool.acquire() as conn:
            admin_count = await conn.fetchval(
                "SELECT COUNT(*) FROM oauth_access_tokens WHERE scope_permission = 'admin'"
            )
        assert admin_count == 0

    @pytest.mark.asyncio
    async def test_null_contexts_stored_as_null(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            _, row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write", contexts=None),
                resource=_RESOURCE,
            )
        assert row["scope_contexts"] is None


# ---------------------------------------------------------------------------
# find_active_access_token
# ---------------------------------------------------------------------------


class TestFindActiveAccessToken:
    @pytest.mark.asyncio
    async def test_finds_active_token(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, _ = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, plaintext)
        assert row is not None

    @pytest.mark.asyncio
    async def test_unknown_token_returns_none(self, pool):
        fake = generate_oauth_access_token()
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, fake)
        assert row is None

    @pytest.mark.asyncio
    async def test_revoked_token_returns_none(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, at_row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
            await conn.execute(
                "UPDATE oauth_access_tokens SET revoked_at = now() WHERE id = $1::uuid",
                at_row["id"],
            )
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, plaintext)
        assert row is None

    @pytest.mark.asyncio
    async def test_expired_token_returns_none(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, at_row = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
            await conn.execute(
                "UPDATE oauth_access_tokens SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE id = $1::uuid",
                at_row["id"],
            )
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, plaintext)
        assert row is None

    @pytest.mark.asyncio
    async def test_find_returns_scope_fields(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="read", contexts=["ctx-q"], kinds=["fact"])
        async with pool.acquire() as conn:
            plaintext, _ = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, plaintext)
        assert row is not None
        assert row["scope_permission"] == "read"
        assert list(row["scope_contexts"]) == ["ctx-q"]
        assert list(row["scope_kinds"]) == ["fact"]

    @pytest.mark.asyncio
    async def test_find_checks_user_is_active(self, pool):
        """find_active_access_token must fail for deactivated users."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, _ = await create_access_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
            # Deactivate the user
            await conn.execute(
                "UPDATE users SET is_active = false WHERE id = $1::uuid", user["id"]
            )
        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, plaintext)
        assert row is None


# ---------------------------------------------------------------------------
# create_refresh_token
# ---------------------------------------------------------------------------


class TestCreateRefreshToken:
    @pytest.mark.asyncio
    async def test_returns_plaintext_and_row(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, row = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        assert plaintext.startswith("or_")
        assert row is not None

    @pytest.mark.asyncio
    async def test_hash_stored_not_plaintext(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            good = await conn.fetchrow(
                "SELECT id FROM oauth_refresh_tokens WHERE token_hash = $1",
                hash_token(plaintext),
            )
        assert good is not None


# ---------------------------------------------------------------------------
# rotate_refresh
# ---------------------------------------------------------------------------


class TestRotateRefresh:
    @pytest.mark.asyncio
    async def test_rotate_returns_new_access_and_refresh(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="write", contexts=["ctx-r"])
        async with pool.acquire() as conn:
            refresh_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert result is not None
        new_access, new_refresh, at_row, rt_row = result
        assert new_access.startswith("ot_")
        assert new_refresh.startswith("or_")

    @pytest.mark.asyncio
    async def test_old_refresh_revoked_after_rotation(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            refresh_plaintext, rt_row = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        old_rt_id = rt_row["id"]
        async with pool.acquire() as conn:
            await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        # Old refresh token must be revoked
        async with pool.acquire() as conn:
            old = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_refresh_tokens WHERE id = $1::uuid", old_rt_id
            )
        assert old["revoked_at"] is not None

    @pytest.mark.asyncio
    async def test_rotate_scope_propagated_to_new_tokens(self, pool):
        user = await _make_user(pool)
        client = await _make_client(pool)
        scope = Scope(permission="read", contexts=["ctx-z"], kinds=["note"])
        async with pool.acquire() as conn:
            refresh_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=scope,
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert result is not None
        _, _, at_row, rt_row = result
        assert at_row["scope_permission"] == "read"
        assert list(at_row["scope_contexts"]) == ["ctx-z"]
        assert list(at_row["scope_kinds"]) == ["note"]
        assert rt_row["scope_permission"] == "read"

    @pytest.mark.asyncio
    async def test_old_refresh_cannot_be_reused(self, pool):
        """After rotation, the old refresh token returns None on next rotate."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            refresh_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        # Try to reuse the old token
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_rotate_unknown_token_returns_none(self, pool):
        client = await _make_client(pool)
        fake = generate_oauth_refresh_token()
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=fake,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_rotate_wrong_client_returns_none(self, pool):
        """Client binding check: rotation must fail if client_id doesn't match."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        other_client = await _make_client(pool, redirect_uris=["https://other.example.com/cb"])
        async with pool.acquire() as conn:
            refresh_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(other_client["id"]),  # wrong client
                resource=_RESOURCE,
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_rotate_wrong_resource_returns_none(self, pool):
        """Resource binding: rotation must fail if resource doesn't match."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        async with pool.acquire() as conn:
            refresh_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            result = await rotate_refresh(
                conn,
                refresh_token=refresh_plaintext,
                client_id=str(client["id"]),
                resource="https://wrong.example.com/mcp",  # wrong resource
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_reuse_revokes_whole_token_family(self, pool):
        """OAuth 2.0 Security BCP §4.13.2: replaying a rotated (revoked) refresh
        token A revokes the live descendant B it was rotated into — B's refresh
        AND B's access token — so a stolen-then-rotated token cannot leave the
        attacker's live token undetected. The replay itself still fails (None,
        single-use intact) and an oauth_refresh_reuse auth_event is written."""
        user = await _make_user(pool)
        client = await _make_client(pool)

        # A -> rotate -> B
        async with pool.acquire() as conn:
            a_plaintext, _ = await create_refresh_token(
                conn,
                client_id=str(client["id"]),
                user_id=str(user["id"]),
                scope=Scope(permission="write"),
                resource=_RESOURCE,
            )
        async with pool.acquire() as conn:
            first = await rotate_refresh(
                conn,
                refresh_token=a_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert first is not None
        _, b_plaintext, b_at_row, b_rt_row = first
        b_rt_id = b_rt_row["id"]
        b_at_id = b_at_row["id"]

        # Sanity: descendant B is live before the reuse.
        async with pool.acquire() as conn:
            b_before = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_refresh_tokens WHERE id = $1::uuid",
                b_rt_id,
            )
        assert b_before["revoked_at"] is None

        # Replay A (already rotated => revoked) -> reuse detected.
        async with pool.acquire() as conn:
            replay = await rotate_refresh(
                conn,
                refresh_token=a_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert replay is None  # grant still fails; single-use semantics intact

        # The live descendant B (refresh + its access token) is now revoked.
        async with pool.acquire() as conn:
            b_rt = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_refresh_tokens WHERE id = $1::uuid",
                b_rt_id,
            )
            b_at = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_access_tokens WHERE id = $1::uuid",
                b_at_id,
            )
        assert b_rt["revoked_at"] is not None, "descendant refresh token must be revoked"
        assert b_at["revoked_at"] is not None, "descendant access token must be revoked"

        # B can no longer be used to rotate (family kill is effective).
        async with pool.acquire() as conn:
            after = await rotate_refresh(
                conn,
                refresh_token=b_plaintext,
                client_id=str(client["id"]),
                resource=_RESOURCE,
            )
        assert after is None

        # The reuse was audited.
        async with pool.acquire() as conn:
            ev = await conn.fetchrow(
                "SELECT event_type, outcome FROM auth_events "
                "WHERE event_type = 'oauth_refresh_reuse' AND user_id = $1::uuid",
                str(user["id"]),
            )
        assert ev is not None
        assert ev["outcome"] == "failure"
