"""
Integration tests for ocellio.auth.resolve:
  - resolve_scope_from_token (low-level, takes a conn)
  - resolve_scope (FastAPI dependency, takes Request + pool)

Requires a real Postgres (testcontainers, via the shared `pool` fixture).

FastAPI-dependency tests use httpx.AsyncClient + ASGITransport so that the
asyncpg pool, the test coroutine, and the ASGI request handling all share
the same event loop — avoiding the cross-loop InterfaceError that arises
when TestClient (sync) tries to use a pool created on a different loop.
"""
from __future__ import annotations

import pytest
import httpx
from fastapi import FastAPI, Depends, Request

from ocellio.auth.oauth import create_access_token, register_client
from ocellio.auth.resolve import resolve_scope, resolve_scope_from_token
from ocellio.auth.scope import AuthContext, Scope
from ocellio.auth.tokens import generate_oauth_access_token, generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_user_and_token(
    pool,
    *,
    permission: str = "write",
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    expires_at=None,
    revoke: bool = False,
) -> tuple[dict, str, str]:
    """
    Create a user + personal_token.  Returns (user_dict, plaintext, hash).
    If revoke=True the token is revoked after creation.
    """
    async with pool.acquire() as conn:
        # AO1: an admin-scoped token resolves as admin only for an admin user.
        user = await create_user(conn, name="TestUser", is_admin=(permission == "admin"))
        plaintext = generate_personal_token()
        h = hash_token(plaintext)
        row = await create_personal_token(
            conn,
            user_id=user["id"],
            token_hash=h,
            scope=Scope(permission=permission, contexts=contexts, kinds=kinds),
            expires_at=expires_at,
        )
        if revoke:
            await conn.execute(
                "UPDATE personal_tokens SET revoked_at = now() WHERE id = $1::uuid",
                row["id"],
            )
    return user, plaintext, h


# ---------------------------------------------------------------------------
# Tests for resolve_scope_from_token (low-level)
# ---------------------------------------------------------------------------


class TestResolveScopeFromToken:
    @pytest.mark.asyncio
    async def test_valid_pt_token_returns_auth_context(self, pool):
        user, plaintext, _ = await _make_user_and_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert isinstance(auth, AuthContext)

    @pytest.mark.asyncio
    async def test_auth_context_has_correct_user_id(self, pool):
        user, plaintext, _ = await _make_user_and_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.user_id == user["id"]

    @pytest.mark.asyncio
    async def test_actor_id_equals_user_id(self, pool):
        """actor_id must equal user_id for pt_ tokens (contract)."""
        user, plaintext, _ = await _make_user_and_token(pool, permission="admin")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.actor_id == auth.user_id

    @pytest.mark.asyncio
    async def test_token_kind_is_pt(self, pool):
        _, plaintext, _ = await _make_user_and_token(pool, permission="read")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.token_kind == "pt"

    @pytest.mark.asyncio
    async def test_scope_permission_propagated(self, pool):
        _, plaintext, _ = await _make_user_and_token(pool, permission="admin")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.permission == "admin"

    @pytest.mark.asyncio
    async def test_scope_contexts_propagated(self, pool):
        _, plaintext, _ = await _make_user_and_token(
            pool, permission="write", contexts=["ctx-a", "ctx-b"]
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.contexts == ["ctx-a", "ctx-b"]

    @pytest.mark.asyncio
    async def test_scope_kinds_propagated(self, pool):
        _, plaintext, _ = await _make_user_and_token(
            pool, permission="read", kinds=["note", "concept"]
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.kinds == ["note", "concept"]

    @pytest.mark.asyncio
    async def test_null_contexts_means_unrestricted(self, pool):
        _, plaintext, _ = await _make_user_and_token(
            pool, permission="write", contexts=None
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.contexts is None

    @pytest.mark.asyncio
    async def test_revoked_token_returns_none(self, pool):
        _, plaintext, _ = await _make_user_and_token(pool, permission="write", revoke=True)
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None

    @pytest.mark.asyncio
    async def test_expired_token_returns_none(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ExpiredUser", is_admin=False)
            plaintext = generate_personal_token()
            h = hash_token(plaintext)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=h,
                scope=Scope(permission="write"),
            )
            await conn.execute(
                "UPDATE personal_tokens SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE id = $1::uuid",
                row["id"],
            )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None

    @pytest.mark.asyncio
    async def test_unknown_token_returns_none(self, pool):
        fake_token = generate_personal_token()  # never inserted
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, fake_token)
        assert auth is None

    @pytest.mark.asyncio
    async def test_non_handled_prefix_returns_none(self, pool):
        """resolve_scope_from_token returns None for unrecognised prefixes (sh_, etc.)."""
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, "sh_sometoken")
        assert auth is None

    @pytest.mark.asyncio
    async def test_last_used_at_updated_on_resolve(self, pool):
        """Successful resolve must touch last_used_at (AUTH-4 atomic lookup+touch)."""
        async with pool.acquire() as conn:
            user = await create_user(conn, name="TouchUser", is_admin=False)
            plaintext = generate_personal_token()
            h = hash_token(plaintext)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=h,
                scope=Scope(permission="write"),
            )
            assert row["last_used_at"] is None

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None

        # Verify last_used_at was set in the DB
        async with pool.acquire() as conn:
            db_row = await conn.fetchrow(
                "SELECT last_used_at FROM personal_tokens WHERE token_hash = $1",
                hash_token(plaintext),
            )
        assert db_row is not None
        assert db_row["last_used_at"] is not None


# ---------------------------------------------------------------------------
# Tests for resolve_scope (FastAPI dependency)
# ---------------------------------------------------------------------------


def _make_test_app(pool) -> FastAPI:
    """
    Build a minimal FastAPI app that exercises resolve_scope as a dependency.

    The pool is captured in a closure so the same event-loop-bound pool is
    used both for setup (create_user / create_personal_token) and for request
    handling.  Tests call this inside an async test and use httpx.AsyncClient
    with ASGITransport so everything stays on the same event loop.
    """
    app = FastAPI()

    async def _dep(request: Request) -> AuthContext:
        return await resolve_scope(request, pool)

    @app.get("/protected")
    async def protected_route(auth: AuthContext = Depends(_dep)):
        return {
            "user_id": auth.user_id,
            "token_kind": auth.token_kind,
            "permission": auth.scope.permission,
        }

    return app


async def _get(app: FastAPI, path: str, *, headers: dict | None = None) -> httpx.Response:
    """Make a GET request to the ASGI app in the current event loop."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        return await client.get(path, headers=headers or {})


class TestResolveScopeFastAPIDependent:
    @pytest.mark.asyncio
    async def test_valid_bearer_returns_200(self, pool):
        user, plaintext, _ = await _make_user_and_token(pool, permission="write")
        app = _make_test_app(pool)
        r = await _get(app, "/protected", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_valid_bearer_returns_correct_user_id(self, pool):
        user, plaintext, _ = await _make_user_and_token(pool, permission="write")
        app = _make_test_app(pool)
        r = await _get(app, "/protected", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.json()["user_id"] == user["id"]

    @pytest.mark.asyncio
    async def test_valid_bearer_returns_correct_permission(self, pool):
        _, plaintext, _ = await _make_user_and_token(pool, permission="admin")
        app = _make_test_app(pool)
        r = await _get(app, "/protected", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.json()["permission"] == "admin"

    @pytest.mark.asyncio
    async def test_missing_authorization_header_returns_401(self, pool):
        app = _make_test_app(pool)
        r = await _get(app, "/protected")
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_wrong_scheme_returns_401(self, pool):
        app = _make_test_app(pool)
        r = await _get(
            app, "/protected", headers={"Authorization": "Basic dXNlcjpwYXNz"}
        )
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_unknown_token_returns_401(self, pool):
        fake_token = generate_personal_token()  # never inserted
        app = _make_test_app(pool)
        r = await _get(
            app, "/protected", headers={"Authorization": f"Bearer {fake_token}"}
        )
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_revoked_token_returns_401(self, pool):
        _, plaintext, _ = await _make_user_and_token(pool, permission="write", revoke=True)
        app = _make_test_app(pool)
        r = await _get(
            app, "/protected", headers={"Authorization": f"Bearer {plaintext}"}
        )
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_expired_token_returns_401(self, pool):
        async with pool.acquire() as conn:
            user = await create_user(conn, name="ExpUser", is_admin=False)
            plaintext = generate_personal_token()
            h = hash_token(plaintext)
            row = await create_personal_token(
                conn,
                user_id=user["id"],
                token_hash=h,
                scope=Scope(permission="write"),
            )
            await conn.execute(
                "UPDATE personal_tokens SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE id = $1::uuid",
                row["id"],
            )
        app = _make_test_app(pool)
        r = await _get(
            app, "/protected", headers={"Authorization": f"Bearer {plaintext}"}
        )
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_401_detail_is_unauthorized(self, pool):
        """401 response should carry a parseable JSON detail."""
        fake_token = generate_personal_token()
        app = _make_test_app(pool)
        r = await _get(
            app, "/protected", headers={"Authorization": f"Bearer {fake_token}"}
        )
        assert r.status_code == 401
        body = r.json()
        assert "detail" in body


# ---------------------------------------------------------------------------
# Tests for ot_ OAuth access token branch in resolve_scope_from_token
# ---------------------------------------------------------------------------

_RESOURCE = "https://mcp.example.com/mcp"


async def _make_user_client_and_access_token(
    pool,
    *,
    permission: str = "write",
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
) -> tuple[dict, dict, str]:
    """
    Create a user, register a client, and issue an ot_ access token.
    Returns (user_dict, client_dict, plaintext_ot_token).
    """
    async with pool.acquire() as conn:
        user = await create_user(conn, name="OAuthResolveUser", is_admin=False)
        client = await register_client(
            conn,
            client_name="Resolve Test Client",
            redirect_uris=["https://example.com/cb"],
        )
        scope = Scope(permission=permission, contexts=contexts, kinds=kinds)
        plaintext, _ = await create_access_token(
            conn,
            client_id=str(client["id"]),
            user_id=str(user["id"]),
            scope=scope,
            resource=_RESOURCE,
        )
    return user, client, plaintext


class TestResolveOtToken:
    """Tests for the ot_ OAuth access token branch of resolve_scope_from_token."""

    @pytest.mark.asyncio
    async def test_valid_ot_token_returns_auth_context(self, pool):
        user, _, plaintext = await _make_user_client_and_access_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert isinstance(auth, AuthContext)

    @pytest.mark.asyncio
    async def test_ot_token_kind_is_ot(self, pool):
        """token_kind must be 'ot' for OAuth access tokens."""
        _, _, plaintext = await _make_user_client_and_access_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.token_kind == "ot"

    @pytest.mark.asyncio
    async def test_ot_actor_id_equals_user_id(self, pool):
        """actor_id must equal user_id for ot_ tokens (locked contract)."""
        user, _, plaintext = await _make_user_client_and_access_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.actor_id == auth.user_id
        assert auth.user_id == user["id"]

    @pytest.mark.asyncio
    async def test_ot_scope_permission_from_persisted_columns(self, pool):
        """AUTH-1 fix: scope is built from persisted columns, not defaulted."""
        _, _, plaintext = await _make_user_client_and_access_token(pool, permission="read")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.permission == "read"

    @pytest.mark.asyncio
    async def test_ot_scope_contexts_from_persisted_columns(self, pool):
        """AUTH-1 fix: scope_contexts propagated verbatim from the token row."""
        _, _, plaintext = await _make_user_client_and_access_token(
            pool, permission="write", contexts=["ctx-alpha", "ctx-beta"]
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.contexts == ["ctx-alpha", "ctx-beta"]

    @pytest.mark.asyncio
    async def test_ot_scope_kinds_from_persisted_columns(self, pool):
        """AUTH-1 fix: scope_kinds propagated verbatim from the token row."""
        _, _, plaintext = await _make_user_client_and_access_token(
            pool, permission="write", kinds=["note", "fact"]
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.kinds == ["note", "fact"]

    @pytest.mark.asyncio
    async def test_ot_null_contexts_means_unrestricted(self, pool):
        _, _, plaintext = await _make_user_client_and_access_token(
            pool, permission="write", contexts=None
        )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.contexts is None

    @pytest.mark.asyncio
    async def test_ot_token_never_admin(self, pool):
        """AUTH-1 fix: OAuth access tokens cannot yield admin scope (DB CHECK enforces)."""
        user, _, plaintext = await _make_user_client_and_access_token(pool, permission="write")
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None
        assert auth.scope.permission in ("read", "write")
        assert auth.scope.permission != "admin"

    @pytest.mark.asyncio
    async def test_ot_revoked_returns_none(self, pool):
        user, client, plaintext = await _make_user_client_and_access_token(
            pool, permission="write"
        )
        token_hash = hash_token(plaintext)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE oauth_access_tokens SET revoked_at = now() WHERE token_hash = $1",
                token_hash,
            )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None

    @pytest.mark.asyncio
    async def test_ot_expired_returns_none(self, pool):
        user, client, plaintext = await _make_user_client_and_access_token(
            pool, permission="write"
        )
        token_hash = hash_token(plaintext)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE oauth_access_tokens SET expires_at = now() - INTERVAL '1 minute' "
                "WHERE token_hash = $1",
                token_hash,
            )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None

    @pytest.mark.asyncio
    async def test_ot_inactive_user_returns_none(self, pool):
        """ot_ tokens must also check user.is_active."""
        user, _, plaintext = await _make_user_client_and_access_token(pool, permission="write")
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET is_active = false WHERE id = $1::uuid", user["id"]
            )
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is None

    @pytest.mark.asyncio
    async def test_ot_unknown_token_returns_none(self, pool):
        fake = generate_oauth_access_token()
        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, fake)
        assert auth is None

    @pytest.mark.asyncio
    async def test_ot_last_used_at_touched_on_resolve(self, pool):
        """Successful ot_ resolve must touch last_used_at (AUTH-4 atomic touch)."""
        user, client, plaintext = await _make_user_client_and_access_token(
            pool, permission="write"
        )
        token_hash = hash_token(plaintext)

        # Confirm last_used_at is NULL before first resolve
        async with pool.acquire() as conn:
            before = await conn.fetchrow(
                "SELECT last_used_at FROM oauth_access_tokens WHERE token_hash = $1",
                token_hash,
            )
        assert before["last_used_at"] is None

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, plaintext)
        assert auth is not None

        async with pool.acquire() as conn:
            after = await conn.fetchrow(
                "SELECT last_used_at FROM oauth_access_tokens WHERE token_hash = $1",
                token_hash,
            )
        assert after["last_used_at"] is not None
