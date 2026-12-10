"""
Tests for Task 6: wire routers + full suite.

Verifies that:
  - oauth_router is exported from ocellio.auth.__init__
  - auth_router is still exported (regression check)
  - ensure_admin is still exported (regression check)
  - webauthn_router is exported from ocellio.auth.__init__
  - session helpers (create_session, find_active_session, set_session_cookie,
    clear_session_cookie, resolve_session, revoke_session) are exported from
    ocellio.auth.__init__
  - resolve_scope_from_token handles both pt_ and ot_ prefixes correctly
    (end-to-end sanity, no new logic — just wiring)
"""
from __future__ import annotations

import pytest


# ---------------------------------------------------------------------------
# Import-level wiring checks (fail fast if __init__ is wrong)
# ---------------------------------------------------------------------------


class TestInitExports:
    def test_oauth_router_exported_from_auth_init(self):
        """oauth_router must be importable from ocellio.auth directly."""
        from ocellio.auth import oauth_router  # noqa: F401

        assert oauth_router is not None

    def test_auth_router_still_exported(self):
        """auth_router must still be importable (no regression)."""
        from ocellio.auth import auth_router  # noqa: F401

        assert auth_router is not None

    def test_ensure_admin_still_exported(self):
        """ensure_admin must still be importable (no regression)."""
        from ocellio.auth import ensure_admin  # noqa: F401

        assert ensure_admin is not None

    def test_oauth_router_is_fastapi_router(self):
        """oauth_router must be an APIRouter instance."""
        from fastapi import APIRouter

        from ocellio.auth import oauth_router

        assert isinstance(oauth_router, APIRouter)

    def test_auth_router_is_fastapi_router(self):
        """auth_router must be an APIRouter instance."""
        from fastapi import APIRouter

        from ocellio.auth import auth_router

        assert isinstance(auth_router, APIRouter)

    def test_webauthn_router_exported_from_auth_init(self):
        """webauthn_router must be importable from ocellio.auth directly."""
        from ocellio.auth import webauthn_router  # noqa: F401

        assert webauthn_router is not None

    def test_webauthn_router_is_fastapi_router(self):
        """webauthn_router must be an APIRouter instance."""
        from fastapi import APIRouter

        from ocellio.auth import webauthn_router

        assert isinstance(webauthn_router, APIRouter)

    def test_create_session_exported(self):
        """create_session must be importable from ocellio.auth directly."""
        from ocellio.auth import create_session  # noqa: F401

        assert create_session is not None
        assert callable(create_session)

    def test_find_active_session_exported(self):
        """find_active_session must be importable from ocellio.auth directly."""
        from ocellio.auth import find_active_session  # noqa: F401

        assert find_active_session is not None
        assert callable(find_active_session)

    def test_set_session_cookie_exported(self):
        """set_session_cookie must be importable from ocellio.auth directly."""
        from ocellio.auth import set_session_cookie  # noqa: F401

        assert set_session_cookie is not None
        assert callable(set_session_cookie)

    def test_clear_session_cookie_exported(self):
        """clear_session_cookie must be importable from ocellio.auth directly."""
        from ocellio.auth import clear_session_cookie  # noqa: F401

        assert clear_session_cookie is not None
        assert callable(clear_session_cookie)

    def test_resolve_session_exported(self):
        """resolve_session must be importable from ocellio.auth directly."""
        from ocellio.auth import resolve_session  # noqa: F401

        assert resolve_session is not None
        assert callable(resolve_session)

    def test_revoke_session_exported(self):
        """revoke_session must be importable from ocellio.auth directly."""
        from ocellio.auth import revoke_session  # noqa: F401

        assert revoke_session is not None
        assert callable(revoke_session)

    def test_webauthn_router_has_passkey_routes(self):
        """webauthn_router must expose /auth/passkey/* routes."""
        from ocellio.auth import webauthn_router

        paths = {route.path for route in webauthn_router.routes}
        assert "/auth/passkey/register/begin" in paths
        assert "/auth/passkey/register/finish" in paths
        assert "/auth/passkey/login/begin" in paths
        assert "/auth/passkey/login/finish" in paths


# ---------------------------------------------------------------------------
# Dual-prefix resolve (pt_ and ot_) — integration check via shared DB pool
# ---------------------------------------------------------------------------


class TestResolveBothPrefixes:
    @pytest.mark.asyncio
    async def test_pt_token_resolves(self, pool):
        """pt_ personal token must resolve to AuthContext with token_kind='pt'."""
        from ocellio.auth.resolve import resolve_scope_from_token
        from ocellio.auth.tokens import generate_personal_token, hash_token
        from ocellio.auth.users import create_personal_token, create_user
        from ocellio.auth.scope import Scope

        async with pool.acquire() as conn:
            user = await create_user(conn, name="WireTestUserPT", is_admin=False)
            token = generate_personal_token()
            token_hash = hash_token(token)
            scope = Scope(permission="read", contexts=None, kinds=None)
            await create_personal_token(conn, user_id=user["id"], token_hash=token_hash, scope=scope)

        async with pool.acquire() as conn:
            ctx = await resolve_scope_from_token(conn, token)

        assert ctx is not None
        assert ctx.token_kind == "pt"
        assert ctx.scope.permission == "read"

    @pytest.mark.asyncio
    async def test_ot_token_resolves(self, pool):
        """ot_ access token must resolve to AuthContext with token_kind='ot'."""
        from ocellio.auth.resolve import resolve_scope_from_token
        from ocellio.auth.oauth import create_access_token, register_client
        from ocellio.auth.scope import Scope
        from ocellio.auth.users import create_user

        async with pool.acquire() as conn:
            user = await create_user(conn, name="WireTestUserOT", is_admin=False)
            client = await register_client(
                conn,
                client_name="WireTestClient",
                redirect_uris=["https://wire.example.com/cb"],
            )
            scope = Scope(permission="write", contexts=["ctx-wire"], kinds=None)
            at_plain, _ = await create_access_token(
                conn,
                client_id=client["id"],
                user_id=str(user["id"]),
                scope=scope,
                resource="http://testserver/mcp",
            )

        async with pool.acquire() as conn:
            ctx = await resolve_scope_from_token(conn, at_plain)

        assert ctx is not None
        assert ctx.token_kind == "ot"
        assert ctx.scope.permission == "write"
        assert ctx.scope.contexts == ["ctx-wire"]

    @pytest.mark.asyncio
    async def test_unknown_prefix_returns_none(self, pool):
        """Token with unknown prefix returns None (no 401 raised at low-level)."""
        from ocellio.auth.resolve import resolve_scope_from_token

        async with pool.acquire() as conn:
            result = await resolve_scope_from_token(conn, "xx_unknowntoken")

        assert result is None
