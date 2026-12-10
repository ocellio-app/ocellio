"""
Integration tests for OAuth2 token + revoke routes (S2-C-2, Task 4).

Routes under test:
  POST /oauth/token   — authorization_code grant + refresh_token grant
  POST /oauth/revoke  — RFC 7009 token revocation
  GET  /.well-known/oauth-authorization-server  — RFC 8414 (already in Part A, re-verified here)
  GET  /.well-known/oauth-protected-resource    — RFC 9728 (already in Part A, re-verified here)

Locked auth contracts verified:
  - Full code → token happy path (fixture session)
  - PKCE S256: mismatch rejected (wrong verifier)
  - PKCE plain method rejected
  - Reused code rejected (one-time codes)
  - Wrong redirect_uri rejected at token endpoint
  - Refresh rotation: new ot_+or_ issued, old or_ revoked
  - Old refresh cannot be reused after rotation
  - Revoke: 200 for both access and refresh tokens (RFC 7009 §2.2)
  - Revoke: 200 even for unknown token (RFC 7009 §2.2 — no leak)
  - Well-known shapes (issuer, token_endpoint, S256, etc.)
  - scope_permission / scope_contexts / scope_kinds propagated into access token
  - OAuth access tokens NEVER scope_permission='admin'
  - ot_ token resolves via resolve_scope_from_token → AuthContext with correct scope

Tests use:
  - Fixture-injected user_sessions row for session dependency
  - httpx.AsyncClient + ASGITransport (same event loop as testcontainer pool)
  - Real Postgres (testcontainers) via shared `pool` fixture
"""
from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import urlparse, parse_qs

import pytest
import httpx
from fastapi import FastAPI

from ocellio.auth.oauth_routes import router as oauth_router, get_pool as oauth_get_pool
from ocellio.auth.oauth import (
    register_client,
    consume_auth_code,
    find_active_access_token,
)
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import hash_token
from ocellio.auth.users import create_user


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "http://testserver"
MCP_RESOURCE = f"{BASE_URL}/mcp"

_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # 43 chars, RFC 7636 example
_REDIRECT = "https://example.com/callback"


def _make_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_CHALLENGE = _make_code_challenge(_VERIFIER)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _make_app(pool) -> FastAPI:
    app = FastAPI()
    app.include_router(oauth_router)
    app.dependency_overrides[oauth_get_pool] = lambda: pool
    return app


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="TokenRouteUser", is_admin=False)


async def _make_client(pool, redirect_uris: list[str] | None = None) -> dict:
    async with pool.acquire() as conn:
        return await register_client(
            conn,
            client_name="Token Test Client",
            redirect_uris=redirect_uris or [_REDIRECT],
        )


async def _inject_session(pool, user_id: str) -> str:
    """Insert a user_sessions row; return the plaintext st_ token."""
    from ocellio.auth.tokens import _base62_body

    st_token = f"st_{_base62_body(32)}"
    token_hash_val = hash_token(st_token)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_sessions (user_id, token_hash) VALUES ($1::uuid, $2)",
            user_id,
            token_hash_val,
        )
    return st_token


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def _post(app, path, *, cookies=None, data=None, json=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        if json is not None:
            return await client.post(
                path, cookies=cookies or {}, json=json
            )
        return await client.post(
            path, cookies=cookies or {}, data=data or {}
        )


async def _get(app, path, *, cookies=None, params=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        return await client.get(path, cookies=cookies or {}, params=params or {})


# ---------------------------------------------------------------------------
# Full authorize → token flow helper
# ---------------------------------------------------------------------------


async def _do_authorize(
    app,
    pool,
    *,
    user,
    client,
    verifier=_VERIFIER,
    challenge=_CHALLENGE,
    scope_permission="write",
    scope_contexts: str | None = None,
    scope_kinds: str | None = None,
    resource=MCP_RESOURCE,
    redirect=_REDIRECT,
) -> str:
    """Run POST /oauth/authorize and return the issued auth code plaintext."""
    st_token = await _inject_session(pool, user["id"])
    csrf_token = secrets.token_urlsafe(16)

    form: dict = {
        "action": "allow",
        "client_id": client["client_id"],
        "redirect_uri": redirect,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": resource,
        "scope_permission": scope_permission,
        "csrf_token": csrf_token,
        # The signed-in user confirmed the redirect host (AUTH-04 checkbox).
        "trust_host": urlparse(redirect).hostname,
    }
    if scope_contexts:
        form["scope_contexts"] = scope_contexts
    if scope_kinds:
        form["scope_kinds"] = scope_kinds

    r = await _post(
        app,
        "/oauth/authorize",
        cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
        data=form,
    )
    assert r.status_code == 302, f"authorize failed: {r.status_code} {r.text}"
    loc = r.headers["location"]
    qs = parse_qs(urlparse(loc).query)
    return qs["code"][0]


async def _inject_auth_code(
    pool,
    *,
    user,
    client,
    permission: str = "write",
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    challenge=_CHALLENGE,
    redirect=_REDIRECT,
    resource=MCP_RESOURCE,
) -> str:
    """Create an auth code DIRECTLY with an arbitrary scope, bypassing the consent
    route (which since the v1-fix always grants write/unrestricted). Lets us keep
    exercising the auth-code → access-token scope-propagation machinery with scoped
    tokens; consent's fixed grant is covered in test_oauth_routes.py."""
    from ocellio.auth.oauth import create_auth_code

    scope = Scope(permission=permission, contexts=contexts, kinds=kinds)
    async with pool.acquire() as conn:
        code, _ = await create_auth_code(
            conn,
            client_id=client["id"],
            user_id=user["id"],
            redirect_uri=redirect,
            code_challenge=challenge,
            scope=scope,
            resource=resource,
        )
    return code


# ---------------------------------------------------------------------------
# POST /oauth/token — authorization_code grant
# ---------------------------------------------------------------------------


class TestOAuthTokenAuthCodeGrant:
    @pytest.mark.asyncio
    async def test_happy_path_returns_tokens(self, pool):
        """Full code → token happy path returns ot_ and or_ tokens."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        body = r.json()
        assert "access_token" in body
        assert "refresh_token" in body
        assert body["token_type"] == "Bearer"

    @pytest.mark.asyncio
    async def test_access_token_has_ot_prefix(self, pool):
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        assert r.json()["access_token"].startswith("ot_")

    @pytest.mark.asyncio
    async def test_refresh_token_has_or_prefix(self, pool):
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        assert r.json()["refresh_token"].startswith("or_")

    @pytest.mark.asyncio
    async def test_scope_contexts_propagated_into_access_token(self, pool):
        """AUTH-1 fix: scope_contexts from consent must appear in access token row."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _inject_auth_code(
            pool, user=user, client=client, contexts=["ctx-a", "ctx-b"],
        )

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        at = r.json()["access_token"]
        at_hash = hash_token(at)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_contexts FROM oauth_access_tokens WHERE token_hash=$1",
                at_hash,
            )
        assert row is not None
        assert sorted(list(row["scope_contexts"])) == sorted(["ctx-a", "ctx-b"])

    @pytest.mark.asyncio
    async def test_scope_kinds_propagated_into_access_token(self, pool):
        """AUTH-1 fix: scope_kinds from consent must appear in access token row."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _inject_auth_code(
            pool, user=user, client=client, kinds=["note", "fact"],
        )

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        at = r.json()["access_token"]
        at_hash = hash_token(at)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_kinds FROM oauth_access_tokens WHERE token_hash=$1",
                at_hash,
            )
        assert row is not None
        assert sorted(list(row["scope_kinds"])) == sorted(["note", "fact"])

    @pytest.mark.asyncio
    async def test_oauth_access_token_never_admin(self, pool):
        """AUTH-1 fix: OAuth access tokens are NEVER scope_permission='admin'."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        at_hash = hash_token(r.json()["access_token"])
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_permission FROM oauth_access_tokens WHERE token_hash=$1",
                at_hash,
            )
        assert row is not None
        assert row["scope_permission"] in ("read", "write")

    @pytest.mark.asyncio
    async def test_pkce_mismatch_rejected(self, pool):
        """Wrong code_verifier → 400 invalid_grant."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        wrong_verifier = "A" * 43  # correct length, wrong value
        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": wrong_verifier,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_pkce_plain_method_rejected(self, pool):
        """PKCE plain method: even if verifier matches the literal challenge, reject."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        # Sending the verifier equal to the challenge would be "plain" semantics.
        # The token endpoint always uses S256 — it doesn't accept a method param,
        # and the stored challenge is always an S256 hash.
        # We test via sending a verifier that is identical to the stored challenge
        # (which is what plain would do) — this MUST fail the S256 check.
        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _CHALLENGE,  # challenge itself, not the actual verifier
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_reused_code_rejected(self, pool):
        """One-time code: second use returns 400."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        # First use — should succeed
        r1 = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r1.status_code == 200

        # Second use — must be rejected
        r2 = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r2.status_code == 400

    @pytest.mark.asyncio
    async def test_wrong_redirect_uri_rejected(self, pool):
        """redirect_uri at token endpoint must exactly match auth code's redirect_uri."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://evil.example.com/steal",
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_unknown_code_rejected(self, pool):
        """Unknown/fake code → 400."""
        app = _make_app(pool)
        client = await _make_client(pool)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": "code_fakefakefakefakefakefakefakexx",
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_access_token_resolvable_via_resolve_scope(self, pool):
        """Issued ot_ token must be resolvable via resolve_scope_from_token."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _inject_auth_code(
            pool, user=user, client=client, permission="read", contexts=["ctx-x"],
        )

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        at = r.json()["access_token"]

        async with pool.acquire() as conn:
            auth_ctx = await resolve_scope_from_token(conn, at)

        assert auth_ctx is not None
        assert auth_ctx.token_kind == "ot"
        assert auth_ctx.user_id == str(user["id"])
        assert auth_ctx.scope.permission == "read"
        assert auth_ctx.scope.contexts == ["ctx-x"]

    @pytest.mark.asyncio
    async def test_missing_grant_type_rejected(self, pool):
        """Missing grant_type → 400 or 422."""
        app = _make_app(pool)
        client = await _make_client(pool)

        r = await _post(app, "/oauth/token", data={
            "code": "code_somevalue0000000000000000000",
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
        })
        assert r.status_code in (400, 422)

    @pytest.mark.asyncio
    async def test_unsupported_grant_type_rejected(self, pool):
        """Unsupported grant_type → 400."""
        app = _make_app(pool)
        r = await _post(app, "/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "client_whatever",
        })
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# POST /oauth/token — refresh_token grant
# ---------------------------------------------------------------------------


class TestOAuthTokenRefreshGrant:
    async def _get_tokens(self, app, pool) -> tuple[str, str, dict, dict]:
        """Helper: full flow → (access_plaintext, refresh_plaintext, user, client)."""
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        body = r.json()
        return body["access_token"], body["refresh_token"], user, client

    @pytest.mark.asyncio
    async def test_refresh_returns_new_tokens(self, pool):
        """Refresh grant issues new ot_ + or_ tokens."""
        app = _make_app(pool)
        _, refresh_token, user, client = await self._get_tokens(app, pool)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["access_token"].startswith("ot_")
        assert body["refresh_token"].startswith("or_")

    @pytest.mark.asyncio
    async def test_refresh_issues_different_tokens(self, pool):
        """New tokens must differ from the originals."""
        app = _make_app(pool)
        old_at, old_rt, user, client = await self._get_tokens(app, pool)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["access_token"] != old_at
        assert body["refresh_token"] != old_rt

    @pytest.mark.asyncio
    async def test_old_refresh_token_revoked_after_rotation(self, pool):
        """Old or_ token must have revoked_at set after rotation."""
        app = _make_app(pool)
        _, old_rt, user, client = await self._get_tokens(app, pool)
        old_rt_hash = hash_token(old_rt)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_refresh_tokens WHERE token_hash=$1",
                old_rt_hash,
            )
        assert row is not None
        assert row["revoked_at"] is not None

    @pytest.mark.asyncio
    async def test_old_refresh_token_cannot_be_reused(self, pool):
        """After rotation, old or_ → 400 on second use."""
        app = _make_app(pool)
        _, old_rt, user, client = await self._get_tokens(app, pool)

        # First rotation — should succeed
        r1 = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r1.status_code == 200

        # Reuse the old token — must be rejected
        r2 = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r2.status_code == 400

    @pytest.mark.asyncio
    async def test_refresh_scope_preserved(self, pool):
        """New access token after rotation must carry the original scope."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _inject_auth_code(
            pool, user=user, client=client, permission="read",
            contexts=["ctx-p"], kinds=["note"],
        )
        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        old_rt = r.json()["refresh_token"]

        r2 = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r2.status_code == 200
        new_at = r2.json()["access_token"]
        new_at_hash = hash_token(new_at)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_permission, scope_contexts, scope_kinds "
                "FROM oauth_access_tokens WHERE token_hash=$1",
                new_at_hash,
            )
        assert row is not None
        assert row["scope_permission"] == "read"
        assert sorted(list(row["scope_contexts"])) == ["ctx-p"]
        assert sorted(list(row["scope_kinds"])) == ["note"]

    @pytest.mark.asyncio
    async def test_refresh_unknown_token_rejected(self, pool):
        """Fake refresh token → 400."""
        app = _make_app(pool)
        client = await _make_client(pool)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": "or_fakefakefakefakefakefakefakexx",
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_refresh_wrong_client_rejected(self, pool):
        """Refresh token bound to client A must be rejected when client B presents it."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client_a = await _make_client(pool)
        client_b = await _make_client(pool, redirect_uris=["https://b.example.com/cb"])

        code = await _do_authorize(app, pool, user=user, client=client_a)
        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client_a["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        old_rt = r.json()["refresh_token"]

        r2 = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client_b["client_id"],  # wrong client
            "resource": MCP_RESOURCE,
        })
        assert r2.status_code == 400


# ---------------------------------------------------------------------------
# POST /oauth/revoke (RFC 7009)
# ---------------------------------------------------------------------------


class TestOAuthRevoke:
    async def _get_tokens_dict(self, app, pool) -> tuple[str, str, dict]:
        user = await _make_user(pool)
        client = await _make_client(pool)
        code = await _do_authorize(app, pool, user=user, client=client)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r.status_code == 200
        body = r.json()
        return body["access_token"], body["refresh_token"], client

    @pytest.mark.asyncio
    async def test_revoke_access_token_returns_200(self, pool):
        """RFC 7009 §2.2: revoke always returns 200."""
        app = _make_app(pool)
        at, _, client = await self._get_tokens_dict(app, pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": at,
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_revoke_refresh_token_returns_200(self, pool):
        app = _make_app(pool)
        _, rt, client = await self._get_tokens_dict(app, pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": rt,
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_revoke_unknown_token_returns_200(self, pool):
        """RFC 7009 §2.2: revoke returns 200 even for unknown tokens (no leak)."""
        app = _make_app(pool)
        client = await _make_client(pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": "ot_unknownxxxxxxxxxxxxxxxxxxxxxxxxx",
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_revoke_access_token_makes_it_inactive(self, pool):
        """After revoke, the access token must not be findable as active."""
        app = _make_app(pool)
        at, _, client = await self._get_tokens_dict(app, pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": at,
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

        async with pool.acquire() as conn:
            row = await find_active_access_token(conn, at)
        assert row is None

    @pytest.mark.asyncio
    async def test_revoke_refresh_token_makes_it_inactive(self, pool):
        """After revoke, the refresh token must have revoked_at set."""
        app = _make_app(pool)
        _, rt, client = await self._get_tokens_dict(app, pool)
        rt_hash = hash_token(rt)

        r = await _post(app, "/oauth/revoke", data={
            "token": rt,
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT revoked_at FROM oauth_refresh_tokens WHERE token_hash=$1",
                rt_hash,
            )
        assert row is not None
        assert row["revoked_at"] is not None

    @pytest.mark.asyncio
    async def test_revoke_with_token_type_hint_access_token(self, pool):
        """RFC 7009: token_type_hint='access_token' is accepted."""
        app = _make_app(pool)
        at, _, client = await self._get_tokens_dict(app, pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": at,
            "token_type_hint": "access_token",
            "client_id": client["client_id"],
        })
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_revoke_with_token_type_hint_refresh_token(self, pool):
        """RFC 7009: token_type_hint='refresh_token' is accepted."""
        app = _make_app(pool)
        _, rt, client = await self._get_tokens_dict(app, pool)

        r = await _post(app, "/oauth/revoke", data={
            "token": rt,
            "token_type_hint": "refresh_token",
            "client_id": client["client_id"],
        })
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Well-known endpoints (re-verify shape with the full router including token)
# ---------------------------------------------------------------------------


class TestWellKnownFull:
    @pytest.mark.asyncio
    async def test_authorization_server_metadata_shape(self, pool):
        """RFC 8414: all required fields present."""
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-authorization-server")
        assert r.status_code == 200
        body = r.json()
        assert body["issuer"] == BASE_URL
        assert body["authorization_endpoint"] == f"{BASE_URL}/oauth/authorize"
        assert body["token_endpoint"] == f"{BASE_URL}/oauth/token"
        assert body["registration_endpoint"] == f"{BASE_URL}/oauth/register"
        assert body["revocation_endpoint"] == f"{BASE_URL}/oauth/revoke"
        assert body["code_challenge_methods_supported"] == ["S256"]
        assert body["token_endpoint_auth_methods_supported"] == ["none"]
        assert set(body["grant_types_supported"]) == {"authorization_code", "refresh_token"}

    @pytest.mark.asyncio
    async def test_protected_resource_metadata_shape(self, pool):
        """RFC 9728: resource field and authorization_servers present."""
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-protected-resource")
        assert r.status_code == 200
        body = r.json()
        assert body["resource"] == f"{BASE_URL}/mcp"
        assert isinstance(body["authorization_servers"], list)
        assert BASE_URL in body["authorization_servers"]
        assert "bearer_methods_supported" in body


# ---------------------------------------------------------------------------
# FIX B: RFC 8707 resource validation at token endpoint
# ---------------------------------------------------------------------------


class TestTokenResourceValidation:
    """FIX B: token grant must reject a resource that mismatches the auth code's
    bound resource."""

    @pytest.mark.asyncio
    async def test_authcode_wrong_resource_rejected(self, pool):
        """Token grant with resource != code's bound resource → 400 invalid_target."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        code = await _do_authorize(app, pool, user=user, client=client, resource=MCP_RESOURCE)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": "https://evil.example/other",  # mismatch
        })
        assert r.status_code == 400
        body = r.json()
        assert body.get("detail", {}).get("error") == "invalid_target" or "invalid_target" in str(body)

    @pytest.mark.asyncio
    async def test_authcode_absent_resource_still_works(self, pool):
        """Token grant without resource param → uses stored resource → 200."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        code = await _do_authorize(app, pool, user=user, client=client, resource=MCP_RESOURCE)

        r = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            # no resource param
        })
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# FIX D: rotate_refresh atomicity + superseded_by chain
# ---------------------------------------------------------------------------


class TestRotateRefreshAtomicity:
    """FIX D: after rotation, the old refresh row has revoked_at set AND
    superseded_by == new refresh token's id."""

    @pytest.mark.asyncio
    async def test_old_refresh_has_superseded_by_after_rotation(self, pool):
        """After rotate, old.superseded_by must equal the new refresh token's DB id."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        # Full flow to get initial tokens
        code = await _do_authorize(app, pool, user=user, client=client)
        r1 = await _post(app, "/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT,
            "code_verifier": _VERIFIER,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r1.status_code == 200
        old_rt = r1.json()["refresh_token"]
        old_rt_hash = hash_token(old_rt)

        # Rotate
        r2 = await _post(app, "/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": old_rt,
            "client_id": client["client_id"],
            "resource": MCP_RESOURCE,
        })
        assert r2.status_code == 200
        new_rt = r2.json()["refresh_token"]
        new_rt_hash = hash_token(new_rt)

        async with pool.acquire() as conn:
            old_row = await conn.fetchrow(
                "SELECT revoked_at, superseded_by FROM oauth_refresh_tokens WHERE token_hash=$1",
                old_rt_hash,
            )
            new_row = await conn.fetchrow(
                "SELECT id FROM oauth_refresh_tokens WHERE token_hash=$1",
                new_rt_hash,
            )

        assert old_row is not None
        # revoked_at must be set
        assert old_row["revoked_at"] is not None
        # superseded_by must point to the new refresh token's id
        assert old_row["superseded_by"] is not None
        assert str(old_row["superseded_by"]) == str(new_row["id"])
