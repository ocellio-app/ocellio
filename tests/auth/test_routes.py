"""
Integration tests for ocellio.auth.routes:
  GET  /auth/me     — returns resolved scope for authenticated user
  POST /auth/tokens — admin-only; mints a scoped personal token

Tests use httpx.AsyncClient + ASGITransport (same event loop as the pool) so
that the testcontainer Postgres pool created in async fixtures is reachable from
request handlers without cross-loop InterfaceError.

Locked auth contracts verified here:
- /auth/me returns {permission, contexts, kinds} for the resolved scope.
- POST /auth/tokens requires admin permission; non-admin gets 403.
- POST /auth/tokens mints a new pt_ token and returns {token} exactly once.
- The minted token resolves with the requested scope via resolve_scope_from_token.
- Only the hash is stored; the plaintext is returned once and not persisted.
"""
from __future__ import annotations

import pytest
import httpx
from fastapi import FastAPI

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.routes import router
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _make_app(pool) -> FastAPI:
    """
    Minimal FastAPI app that mounts the auth router with a pool injected via
    dependency override.  The pool override makes the router use the
    testcontainer pool rather than the production pool.
    """
    from ocellio.auth.routes import get_pool  # dependency callable

    app = FastAPI()
    app.include_router(router)

    # Override the pool dependency so routes use the test pool.
    app.dependency_overrides[get_pool] = lambda: pool

    return app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user_and_token(
    pool,
    *,
    permission: str = "write",
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
) -> tuple[dict, str]:
    """Create a user + personal token; returns (user_dict, plaintext_token)."""
    async with pool.acquire() as conn:
        user = await create_user(conn, name="TestUser", is_admin=(permission == "admin"))
        plaintext = generate_personal_token()
        h = hash_token(plaintext)
        await create_personal_token(
            conn,
            user_id=user["id"],
            token_hash=h,
            scope=Scope(permission=permission, contexts=contexts, kinds=kinds),
        )
    return user, plaintext


async def _client_get(app: FastAPI, path: str, *, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        return await client.get(path, headers=headers or {})


async def _client_post(
    app: FastAPI,
    path: str,
    *,
    headers: dict | None = None,
    json: dict | None = None,
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        return await client.post(path, headers=headers or {}, json=json or {})


# ---------------------------------------------------------------------------
# GET /auth/me
# ---------------------------------------------------------------------------


class TestAuthMe:
    @pytest.mark.asyncio
    async def test_me_returns_200_for_valid_token(self, pool):
        _, plaintext = await _make_user_and_token(pool, permission="write")
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_me_returns_permission(self, pool):
        _, plaintext = await _make_user_and_token(pool, permission="read")
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["permission"] == "read"

    @pytest.mark.asyncio
    async def test_me_returns_admin_scope(self, pool):
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["permission"] == "admin"

    @pytest.mark.asyncio
    async def test_me_returns_contexts_null_for_unrestricted(self, pool):
        _, plaintext = await _make_user_and_token(pool, permission="write", contexts=None)
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["contexts"] is None

    @pytest.mark.asyncio
    async def test_me_returns_contexts_list(self, pool):
        _, plaintext = await _make_user_and_token(
            pool, permission="write", contexts=["ctx-a", "ctx-b"]
        )
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["contexts"] == ["ctx-a", "ctx-b"]

    @pytest.mark.asyncio
    async def test_me_returns_kinds_null_for_unrestricted(self, pool):
        _, plaintext = await _make_user_and_token(pool, permission="write", kinds=None)
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["kinds"] is None

    @pytest.mark.asyncio
    async def test_me_returns_kinds_list(self, pool):
        _, plaintext = await _make_user_and_token(
            pool, permission="admin", kinds=["note", "concept"]
        )
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        assert body["kinds"] == ["note", "concept"]

    @pytest.mark.asyncio
    async def test_me_returns_401_without_token(self, pool):
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me")
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_me_returns_401_for_invalid_token(self, pool):
        fake = generate_personal_token()  # never inserted
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {fake}"})
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_me_response_has_no_extra_identity_fields(self, pool):
        """Scope-only response: no user_id or token secrets in the body."""
        _, plaintext = await _make_user_and_token(pool, permission="write")
        app = _make_app(pool)
        r = await _client_get(app, "/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
        assert r.status_code == 200
        body = r.json()
        # Must contain scope fields
        assert "permission" in body
        assert "contexts" in body
        assert "kinds" in body
        # Must NOT expose identity or token secrets
        assert "user_id" not in body
        assert "token_hash" not in body


# ---------------------------------------------------------------------------
# POST /auth/tokens
# ---------------------------------------------------------------------------


class TestAuthTokensMint:
    @pytest.mark.asyncio
    async def test_admin_can_mint_token(self, pool):
        """Admin minting a new write-scoped token returns 201."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write", "label": "agent-token"},
        )
        assert r.status_code == 201

    @pytest.mark.asyncio
    async def test_admin_mint_is_audited_and_refuses_reserved_label(self, pool):
        """a50: the API mint writes token_issued (a leaked admin bearer minting a
        successor leaves a trace) and refuses the admin sign-in label."""
        plaintext = generate_personal_token()
        await ensure_admin(pool, hash_token(plaintext))
        app = _make_app(pool)
        bearer = {"Authorization": f"Bearer {plaintext}"}
        r = await _client_post(app, "/auth/tokens", headers=bearer,
                               json={"permission": "admin", "label": " Bootstrap-Admin"})
        assert r.status_code == 422 and r.json()["detail"] == "label_reserved"
        r = await _client_post(app, "/auth/tokens", headers=bearer,
                               json={"permission": "write", "label": "agent"})
        assert r.status_code == 201
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT source, detail->>'label' AS label FROM auth_events "
                "WHERE event_type = 'token_issued'")
            n = await conn.fetchval("SELECT count(*) FROM personal_tokens")
        assert [(x["source"], x["label"]) for x in rows] == [("api", "agent")]
        assert n == 2  # bootstrap-admin + agent; the reserved label made none

    @pytest.mark.asyncio
    async def test_admin_mint_returns_token_key(self, pool):
        """Response body must contain a 'token' key."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write"},
        )
        assert r.status_code == 201
        body = r.json()
        assert "token" in body

    @pytest.mark.asyncio
    async def test_minted_token_has_pt_prefix(self, pool):
        """The minted plaintext token must start with 'pt_'."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read"},
        )
        assert r.status_code == 201
        minted = r.json()["token"]
        assert minted.startswith("pt_")

    @pytest.mark.asyncio
    async def test_minted_token_is_resolvable(self, pool):
        """The returned token must resolve to an AuthContext via resolve_scope_from_token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write", "contexts": ["ctx-a"], "kinds": ["note"]},
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, minted)
        assert auth is not None
        assert auth.scope.permission == "write"

    @pytest.mark.asyncio
    async def test_minted_token_scope_contexts_propagated(self, pool):
        """Contexts requested at mint time must be stored and resolvable."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read", "contexts": ["ctx-x", "ctx-y"]},
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, minted)
        assert auth is not None
        assert auth.scope.contexts == ["ctx-x", "ctx-y"]

    @pytest.mark.asyncio
    async def test_minted_token_scope_kinds_propagated(self, pool):
        """Kinds requested at mint time must be stored and resolvable."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read", "kinds": ["fact", "decision"]},
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, minted)
        assert auth is not None
        assert auth.scope.kinds == ["fact", "decision"]

    @pytest.mark.asyncio
    async def test_minted_token_plaintext_not_in_db(self, pool):
        """Only the hash should be stored; plaintext must not appear in token_hash column."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write"},
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        # The stored value must be the sha256 hash, not the plaintext
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT token_hash FROM personal_tokens WHERE token_hash = $1",
                minted,  # plaintext — should NOT match
            )
        assert row is None  # plaintext is not stored

        # The hash IS stored
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT token_hash FROM personal_tokens WHERE token_hash = $1",
                hash_token(minted),
            )
        assert row is not None

    @pytest.mark.asyncio
    async def test_non_admin_write_token_cannot_mint(self, pool):
        """A write-scoped token must be rejected with 403."""
        _, plaintext = await _make_user_and_token(pool, permission="write")
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read"},
        )
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_non_admin_read_token_cannot_mint(self, pool):
        """A read-scoped token must be rejected with 403."""
        _, plaintext = await _make_user_and_token(pool, permission="read")
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read"},
        )
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_unauthenticated_cannot_mint(self, pool):
        """No Bearer token → 401."""
        app = _make_app(pool)
        r = await _client_post(app, "/auth/tokens", json={"permission": "read"})
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_mint_requires_permission_field(self, pool):
        """Missing 'permission' in body → 422 validation error."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={},  # missing permission
        )
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_mint_invalid_permission_value_rejected(self, pool):
        """permission must be read|write|admin; invalid value → 422."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "superuser"},
        )
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_minted_token_uses_admin_user_id(self, pool):
        """Token is minted under the admin's user_id (from AuthContext)."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write"},
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        # Resolve the minted token and check user_id matches the admin
        async with pool.acquire() as conn:
            admin_auth = await resolve_scope_from_token(conn, plaintext)
            minted_auth = await resolve_scope_from_token(conn, minted)
        assert admin_auth is not None
        assert minted_auth is not None
        assert minted_auth.user_id == admin_auth.user_id

    @pytest.mark.asyncio
    async def test_two_mints_produce_distinct_tokens(self, pool):
        """Each mint call returns a unique token."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)

        r1 = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read"},
        )
        r2 = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "read"},
        )
        assert r1.status_code == 201
        assert r2.status_code == 201
        assert r1.json()["token"] != r2.json()["token"]

    @pytest.mark.asyncio
    async def test_mint_with_null_contexts_creates_unrestricted_token(self, pool):
        """Omitting 'contexts' in the body creates a token with contexts=None."""
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        await ensure_admin(pool, token_hash)
        app = _make_app(pool)
        r = await _client_post(
            app,
            "/auth/tokens",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"permission": "write"},  # no contexts key
        )
        assert r.status_code == 201
        minted = r.json()["token"]

        async with pool.acquire() as conn:
            auth = await resolve_scope_from_token(conn, minted)
        assert auth is not None
        assert auth.scope.contexts is None


class TestMintRestrictedAdmin:
    """a48 pre-merge review: an admin token limited to contexts or kinds must
    not mint a token beyond its own limit — that token could open the web."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [{"contexts": ["dev"]}, {"kinds": ["task"]}],
                             ids=["contexts", "kinds"])
    async def test_restricted_admin_token_cannot_mint(self, pool, limit):
        _, plaintext = await _make_user_and_token(pool, permission="admin", **limit)
        app = _make_app(pool)
        r = await _client_post(app, "/auth/tokens",
                               headers={"Authorization": f"Bearer {plaintext}"},
                               json={"permission": "admin"})
        assert r.status_code == 403
        assert r.json()["detail"] == "restricted_token"
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT count(*) FROM personal_tokens") == 1
