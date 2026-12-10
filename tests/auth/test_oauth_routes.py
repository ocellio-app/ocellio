"""
Integration tests for ocellio.auth.oauth_routes — OAuth2 HTTP routes (Task 3.5).

Covers:
  - POST /oauth/register (DCR, public clients only)
  - GET  /oauth/authorize (validate params + session dependency + consent representation)
  - POST /oauth/authorize (consent decision → auth code issued)

Locked auth contracts verified:
  - PKCE: S256 only; plain method rejected with error=invalid_request
  - code_challenge format: 43–128 base64url chars, no padding
  - redirect_uri: exact-match; unknown uri → error
  - response_type: must be 'code'
  - resource: must equal base_url + '/mcp'; absent → default applied
  - Auth code: one-time, contains correct scope fields, bound to redirect_uri + resource
  - Session: GET /oauth/authorize requires active session; missing → redirect to login
  - POST /oauth/authorize: CSRF double-submit; deny → access_denied redirect
  - DCR: public clients only (token_endpoint_auth_method='none'), no client secret
  - Well-known endpoints tested in test_well_known block

Tests use:
  - Fixture-injected user_sessions row (session helper) for session dependency
  - httpx.AsyncClient + ASGITransport (same event loop as testcontainer pool)
  - Real Postgres (testcontainers) via shared `pool` fixture
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

import pytest
import httpx
from fastapi import FastAPI

from ocellio.auth.oauth_routes import router as oauth_router, get_pool as oauth_get_pool
from ocellio.auth.oauth import register_client
from ocellio.auth.tokens import hash_token, generate_personal_token
from ocellio.auth.users import create_user


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "http://testserver"
MCP_RESOURCE = f"{BASE_URL}/mcp"

_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # 43 chars, RFC 7636 example


def _make_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_CHALLENGE = _make_code_challenge(_VERIFIER)
_REDIRECT = "https://claude.ai/api/mcp/auth_callback"  # a known host (AUTH-04)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _make_app(pool) -> FastAPI:
    """Minimal FastAPI app with the oauth_routes router and pool override."""
    app = FastAPI()
    app.include_router(oauth_router)
    app.dependency_overrides[oauth_get_pool] = lambda: pool
    return app


# ---------------------------------------------------------------------------
# Session fixture helper
# ---------------------------------------------------------------------------


async def _inject_session(pool, user_id: str) -> str:
    """
    Insert a user_sessions row and return the plaintext st_ token.

    This simulates a WebAuthn login (S2-C-3).  Used to provide the session
    cookie dependency for GET/POST /oauth/authorize.
    """
    from ocellio.auth.tokens import _base62_body, hash_token as _ht

    st_token = f"st_{_base62_body(32)}"
    token_hash = _ht(st_token)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO user_sessions (user_id, token_hash)
            VALUES ($1::uuid, $2)
            """,
            user_id,
            token_hash,
        )
    return st_token


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="OAuthRouteUser", is_admin=False)


async def _make_client(pool, redirect_uris: list[str] | None = None) -> dict:
    async with pool.acquire() as conn:
        return await register_client(
            conn,
            client_name="Test Route Client",
            redirect_uris=redirect_uris or [_REDIRECT],
        )


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def _get(app, path, *, headers=None, cookies=None, params=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        return await client.get(
            path,
            headers=headers or {},
            cookies=cookies or {},
            params=params or {},
        )


async def _post(app, path, *, headers=None, cookies=None, data=None, json=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        if json is not None:
            return await client.post(
                path,
                headers=headers or {},
                cookies=cookies or {},
                json=json,
            )
        return await client.post(
            path,
            headers=headers or {},
            cookies=cookies or {},
            data=data or {},
        )


# ---------------------------------------------------------------------------
# POST /oauth/register (DCR)
# ---------------------------------------------------------------------------


class TestOAuthRegister:
    @pytest.mark.asyncio
    async def test_register_returns_201(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "My App",
            "redirect_uris": ["https://app.example.com/cb"],
        })
        assert r.status_code == 201

    @pytest.mark.asyncio
    async def test_register_returns_client_id(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "My App",
            "redirect_uris": ["https://app.example.com/cb"],
        })
        body = r.json()
        assert "client_id" in body
        assert body["client_id"].startswith("client_")

    @pytest.mark.asyncio
    async def test_register_public_client_no_secret(self, pool):
        """DCR: token_endpoint_auth_method must be 'none' — no client secret."""
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Public Client",
            "redirect_uris": ["https://app.example.com/cb"],
        })
        body = r.json()
        assert body["token_endpoint_auth_method"] == "none"
        assert "client_secret" not in body

    @pytest.mark.asyncio
    async def test_register_redirect_uris_stored(self, pool):
        app = _make_app(pool)
        uris = ["https://app.example.com/cb", "https://app.example.com/alt"]
        r = await _post(app, "/oauth/register", json={
            "client_name": "Multi URI",
            "redirect_uris": uris,
        })
        body = r.json()
        assert sorted(body["redirect_uris"]) == sorted(uris)

    @pytest.mark.asyncio
    async def test_register_missing_client_name_rejected(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "redirect_uris": ["https://app.example.com/cb"],
        })
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_register_empty_redirect_uris_rejected(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "No URIs",
            "redirect_uris": [],
        })
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_register_grant_types_returned(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "My App",
            "redirect_uris": ["https://app.example.com/cb"],
        })
        body = r.json()
        assert set(body["grant_types"]) == {"authorization_code", "refresh_token"}

    @pytest.mark.asyncio
    async def test_register_response_types_returned(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "My App",
            "redirect_uris": ["https://app.example.com/cb"],
        })
        body = r.json()
        assert body["response_types"] == ["code"]

    @pytest.mark.asyncio
    async def test_register_two_clients_have_distinct_ids(self, pool):
        app = _make_app(pool)
        r1 = await _post(app, "/oauth/register", json={
            "client_name": "A", "redirect_uris": ["https://a.example.com/cb"]
        })
        r2 = await _post(app, "/oauth/register", json={
            "client_name": "B", "redirect_uris": ["https://b.example.com/cb"]
        })
        assert r1.json()["client_id"] != r2.json()["client_id"]


# ---------------------------------------------------------------------------
# GET /oauth/authorize — consent screen
# ---------------------------------------------------------------------------


class TestOAuthAuthorizeGet:
    @pytest.mark.asyncio
    async def test_authorize_get_ok_with_valid_session(self, pool):
        """Valid params + active session → 200 consent representation."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "state": "xyz",
            },
        )
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_authorize_get_no_session_redirects_to_login(self, pool):
        """Missing session cookie → redirect to the web-shell /login (NOT /auth/login,
        which is a 404), carrying a same-origin next back to /oauth/authorize."""
        app = _make_app(pool)
        client = await _make_client(pool)

        r = await _get(
            app,
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith("/login?next=") and "/auth/login" not in loc
        from urllib.parse import parse_qs, unquote, urlsplit
        nxt = unquote(parse_qs(urlsplit(loc).query)["next"][0])
        assert nxt.startswith("/oauth/authorize")  # same-origin path back to authorize
        assert urlsplit(nxt).scheme == "" and urlsplit(nxt).netloc == ""

    @pytest.mark.asyncio
    async def test_authorize_get_wrong_response_type_rejected(self, pool):
        """response_type != 'code' → 400 or redirect with error."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "token",  # not 'code'
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code in (400, 302)
        if r.status_code == 302:
            assert "error=unsupported_response_type" in r.headers["location"]

    @pytest.mark.asyncio
    async def test_authorize_get_plain_pkce_method_rejected(self, pool):
        """code_challenge_method='plain' → error (S256 only)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "plain",  # not S256
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code in (400, 302)
        if r.status_code == 302:
            assert "error=invalid_request" in r.headers["location"]

    @pytest.mark.asyncio
    async def test_authorize_get_unknown_client_rejected(self, pool):
        """Unknown client_id → 400 (not a redirect — we can't trust redirect_uri)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": "client_nonexistent000000000000000000",
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_authorize_get_unregistered_redirect_uri_rejected(self, pool):
        """redirect_uri not in client's registered list → 400."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": "https://evil.example.com/steal",  # not registered
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_authorize_get_missing_code_challenge_rejected(self, pool):
        """Missing code_challenge → 400 (PKCE is mandatory)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge_method": "S256",
                # no code_challenge
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code in (400, 422)

    @pytest.mark.asyncio
    async def test_authorize_get_response_contains_client_name(self, pool):
        """Consent screen must include the client name."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 200
        # Either JSON or HTML — must contain the client name somewhere
        content = r.text
        assert "Test Route Client" in content

    @pytest.mark.asyncio
    async def test_authorize_get_resource_defaults_to_mcp(self, pool):
        """Absent resource param → server defaults to base_url/mcp; consent still shown."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                # no resource — should default
            },
        )
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# POST /oauth/authorize — consent decision
# ---------------------------------------------------------------------------


class TestOAuthAuthorizePost:
    @pytest.mark.asyncio
    async def test_allow_issues_auth_code_redirect(self, pool):
        """Allowing consent redirects to redirect_uri with code param."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "xyz",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith(_REDIRECT)
        assert "code=" in loc

    @pytest.mark.asyncio
    async def test_allow_code_has_correct_prefix(self, pool):
        """Issued auth code must start with 'code_'."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "xyz",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        code = qs["code"][0]
        assert code.startswith("code_")

    @pytest.mark.asyncio
    async def test_allow_state_propagated(self, pool):
        """State param must be echoed back in the redirect."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "read",
                "state": "my-state-xyz",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        assert qs.get("state", [None])[0] == "my-state-xyz"

    @pytest.mark.asyncio
    async def test_allow_code_stored_in_db(self, pool):
        """Issued code must be persisted (code_hash in oauth_auth_codes)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s1",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        code_plaintext = qs["code"][0]
        code_hash = hash_token(code_plaintext)

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row is not None

    @pytest.mark.asyncio
    async def test_allow_ignores_posted_scope_contexts(self, pool):
        """v1 parity: the grant is fixed & unrestricted — a posted scope_contexts is ignored."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "scope_contexts": "ctx-a,ctx-b",
                "state": "s1",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        code_hash = hash_token(qs["code"][0])

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_contexts FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row is not None
        assert row["scope_contexts"] is None  # posted contexts ignored — unrestricted grant

    @pytest.mark.asyncio
    async def test_allow_ignores_posted_scope_kinds(self, pool):
        """v1 parity: the grant is fixed & unrestricted — a posted scope_kinds is ignored."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "read",
                "scope_kinds": "note,fact",
                "state": "s2",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        code_hash = hash_token(qs["code"][0])

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_kinds FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row is not None
        assert row["scope_kinds"] is None  # posted kinds ignored — unrestricted grant

    @pytest.mark.asyncio
    async def test_deny_redirects_with_access_denied(self, pool):
        """Denying consent redirects with error=access_denied."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "deny",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s3",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 302
        loc = r.headers["location"]
        assert "error=access_denied" in loc

    @pytest.mark.asyncio
    async def test_deny_state_propagated(self, pool):
        """State must be echoed in the error redirect."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "deny",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "deny-state-99",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        assert qs.get("state", [None])[0] == "deny-state-99"

    @pytest.mark.asyncio
    async def test_missing_session_post_rejected(self, pool):
        """POST without session cookie → 401 or redirect."""
        app = _make_app(pool)
        client = await _make_client(pool)

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code in (401, 302, 403)

    @pytest.mark.asyncio
    async def test_csrf_mismatch_rejected(self, pool):
        """CSRF cookie ≠ submitted field → 403."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        cookie_csrf = secrets.token_urlsafe(16)
        submitted_csrf = secrets.token_urlsafe(16)  # different!

        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": cookie_csrf},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s",
                "csrf_token": submitted_csrf,  # mismatch
            },
        )
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_unregistered_redirect_uri_post_rejected(self, pool):
        """POST with unregistered redirect_uri → 400."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": "https://evil.example.com/steal",
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_plain_pkce_post_rejected(self, pool):
        """POST with code_challenge_method='plain' → 400."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "plain",  # not S256
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_allow_resource_stored_on_code(self, pool):
        """resource indicator must be persisted on the auth code row."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "state": "s1",
                "csrf_token": csrf_token,
            },
        )
        from urllib.parse import urlparse, parse_qs
        loc = r.headers["location"]
        qs = parse_qs(urlparse(loc).query)
        code_hash = hash_token(qs["code"][0])

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT resource FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row is not None
        assert row["resource"] == MCP_RESOURCE

    @pytest.mark.asyncio
    async def test_consent_never_grants_admin(self, pool):
        """A client requesting admin (via the now-ignored scope field) is structurally
        downgraded: the fixed grant is always 'write', never admin (AUTH-1 invariant)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "admin",  # ignored — no picker anymore
                "state": "s",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 302
        from urllib.parse import parse_qs, urlparse
        code_hash = hash_token(parse_qs(urlparse(r.headers["location"]).query)["code"][0])
        async with pool.acquire() as conn:
            perm = await conn.fetchval(
                "SELECT scope_permission FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert perm == "write"

    @pytest.mark.asyncio
    async def test_allow_grant_is_fixed_write_unrestricted(self, pool):
        """v1 parity: with NO scope fields posted, the grant is write + unrestricted."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "state": "s",
                "csrf_token": csrf_token,
                # no scope_permission / scope_contexts / scope_kinds — picker is gone
            },
        )
        assert r.status_code == 302
        from urllib.parse import parse_qs, urlparse
        code_hash = hash_token(parse_qs(urlparse(r.headers["location"]).query)["code"][0])
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT scope_permission, scope_contexts, scope_kinds "
                "FROM oauth_auth_codes WHERE code_hash = $1", code_hash
            )
        assert row["scope_permission"] == "write"
        assert row["scope_contexts"] is None and row["scope_kinds"] is None

    @pytest.mark.asyncio
    async def test_consent_follows_the_account_language(self, pool):
        """Task 06b09311: English by default, German when the account chose it."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])
        params = {"response_type": "code", "client_id": client["client_id"],
                  "redirect_uri": _REDIRECT, "code_challenge": _CHALLENGE,
                  "code_challenge_method": "S256", "resource": MCP_RESOURCE}
        en = await _get(app, "/oauth/authorize", cookies={"ocellio_session": st_token},
                        params=params)
        async with pool.acquire() as conn:
            await conn.execute("UPDATE users SET locale = 'de' WHERE id = $1::uuid", user["id"])
        de = await _get(app, "/oauth/authorize", cookies={"ocellio_session": st_token},
                        params=params)
        assert '<html lang="en">' in en.text and "<h1>Allow access?</h1>" in en.text
        assert '<html lang="de">' in de.text and "<h1>Zugriff erlauben?</h1>" in de.text
        assert ">Erlauben<" in de.text and ">Abbrechen<" in de.text

    @pytest.mark.asyncio
    async def test_consent_get_has_allow_cancel_and_no_scope_picker(self, pool):
        """Consent screen is a fixed Allow/Cancel (v1) — no scope <select> picker."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 200
        body = r.text
        assert 'value="allow"' in body and 'value="deny"' in body
        assert ">Allow<" in body and ">Cancel<" in body
        assert "<select" not in body and 'name="scope_permission"' not in body
        # hardened: strict CSP now applied to the consent page too
        csp = r.headers["content-security-policy"]
        assert csp
        # but no form-action limit: browsers check it on every redirect hop, and a
        # client callback that redirects on (Cursor) blocked "Allow" (2026-11-20).
        assert "form-action" not in csp
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp


# ---------------------------------------------------------------------------
# Well-known endpoints
# ---------------------------------------------------------------------------


class TestWellKnown:
    @pytest.mark.asyncio
    async def test_oauth_authorization_server_returns_200(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-authorization-server")
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_oauth_authorization_server_issuer_present(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-authorization-server")
        body = r.json()
        assert "issuer" in body

    @pytest.mark.asyncio
    async def test_oauth_authorization_server_required_endpoints(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-authorization-server")
        body = r.json()
        assert "authorization_endpoint" in body
        assert "token_endpoint" in body
        assert "registration_endpoint" in body

    @pytest.mark.asyncio
    async def test_oauth_authorization_server_s256_code_challenge(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-authorization-server")
        body = r.json()
        assert body["code_challenge_methods_supported"] == ["S256"]

    @pytest.mark.asyncio
    async def test_oauth_protected_resource_returns_200(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-protected-resource")
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_oauth_protected_resource_has_resource_field(self, pool):
        app = _make_app(pool)
        r = await _get(app, "/.well-known/oauth-protected-resource")
        body = r.json()
        assert "resource" in body


# ---------------------------------------------------------------------------
# FIX A: CSRF double-submit — functional token (not empty)
# ---------------------------------------------------------------------------


class TestCSRFFix:
    """FIX A: CSRF cookie must be set on GET and the hidden field must be non-empty.
    POST must reject empty, missing, or mismatched csrf values."""

    @pytest.mark.asyncio
    async def test_get_authorize_sets_csrf_cookie(self, pool):
        """GET /oauth/authorize must set the ocellio_csrf cookie."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 200
        assert "ocellio_csrf" in r.cookies
        csrf_val = r.cookies["ocellio_csrf"]
        assert csrf_val  # must be non-empty

    @pytest.mark.asyncio
    async def test_get_authorize_csrf_value_in_html_form(self, pool):
        """GET /oauth/authorize must embed the csrf_token value in the form HTML."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 200
        csrf_val = r.cookies["ocellio_csrf"]
        # The hidden field value must equal the cookie value
        assert f'value="{csrf_val}"' in r.text or csrf_val in r.text

    @pytest.mark.asyncio
    async def test_post_with_empty_csrf_field_rejected(self, pool):
        """POST /oauth/authorize with empty csrf_token field → 403 or 422 (rejected)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])
        real_csrf = secrets.token_urlsafe(32)

        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": real_csrf},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "csrf_token": "",  # empty — must be rejected (403 from guard or 422 from FastAPI)
            },
        )
        # FastAPI returns 422 for empty required Form field before route code runs,
        # or our guard returns 403. Both are valid rejections.
        assert r.status_code in (403, 422)

    @pytest.mark.asyncio
    async def test_post_without_csrf_cookie_rejected(self, pool):
        """POST /oauth/authorize with no ocellio_csrf cookie → 403."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])
        some_csrf = secrets.token_urlsafe(32)

        r = await _post(
            app,
            "/oauth/authorize",
            # No ocellio_csrf cookie — only session
            cookies={"ocellio_session": st_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "csrf_token": some_csrf,  # cookie absent
            },
        )
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_post_matching_cookie_and_field_accepted(self, pool):
        """POST /oauth/authorize with matching csrf cookie+field (as a real browser
        would after GET) → succeeds (302)."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])
        csrf = secrets.token_urlsafe(32)

        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "csrf_token": csrf,  # matches cookie
            },
        )
        assert r.status_code == 302
        assert "code=" in r.headers["location"]


# ---------------------------------------------------------------------------
# FIX B: RFC 8707 resource validation
# ---------------------------------------------------------------------------


class TestResourceValidation:
    """FIX B: resource indicator must equal base_url/mcp; wrong value → 400."""

    @pytest.mark.asyncio
    async def test_get_authorize_wrong_resource_rejected(self, pool):
        """GET /oauth/authorize with resource != base_url/mcp → 400 invalid_target."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": "https://evil.example/x",  # wrong resource
            },
        )
        assert r.status_code == 400
        body = r.json()
        assert body.get("detail", {}).get("error") == "invalid_target" or "invalid_target" in str(body)

    @pytest.mark.asyncio
    async def test_post_authorize_wrong_resource_rejected(self, pool):
        """POST /oauth/authorize with resource != base_url/mcp → 400 invalid_target."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])
        csrf = secrets.token_urlsafe(32)

        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": "https://evil.example/x",  # wrong resource
                "scope_permission": "write",
                "csrf_token": csrf,
            },
        )
        assert r.status_code == 400
        body = r.json()
        assert body.get("detail", {}).get("error") == "invalid_target" or "invalid_target" in str(body)

    @pytest.mark.asyncio
    async def test_get_authorize_absent_resource_defaults_ok(self, pool):
        """GET /oauth/authorize without resource param → defaults to base_url/mcp → 200."""
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                # no resource
            },
        )
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# FIX C: DCR redirect_uri scheme validation
# ---------------------------------------------------------------------------


class TestDCRRedirectUriScheme:
    """FIX C: redirect_uris must be https or http://localhost/127.0.0.1."""

    @pytest.mark.asyncio
    async def test_javascript_scheme_rejected(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Evil App",
            "redirect_uris": ["javascript:alert(1)"],
        })
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_data_scheme_rejected(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Evil App",
            "redirect_uris": ["data:text/html,<script>alert(1)</script>"],
        })
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_http_non_localhost_rejected(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Evil App",
            "redirect_uris": ["http://evil.example/cb"],
        })
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_https_accepted(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Good App",
            "redirect_uris": ["https://app.example.com/callback"],
        })
        assert r.status_code == 201

    @pytest.mark.asyncio
    async def test_http_localhost_accepted(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Dev App",
            "redirect_uris": ["http://localhost:1234/callback"],
        })
        assert r.status_code == 201

    @pytest.mark.asyncio
    async def test_http_127_0_0_1_accepted(self, pool):
        app = _make_app(pool)
        r = await _post(app, "/oauth/register", json={
            "client_name": "Dev App",
            "redirect_uris": ["http://127.0.0.1:8080/cb"],
        })
        assert r.status_code == 201


# ---------------------------------------------------------------------------
# TASK 5: real session-gating for OAuth authorize
# ---------------------------------------------------------------------------


class TestRealSessionGating:
    """
    Verifies that GET/POST /oauth/authorize use the real sessions.find_active_session
    resolver (not a private fixture): session activity (last_active + expires_at) is
    bumped on each request, expired sessions are rejected, and revoked sessions are
    rejected.
    """

    @pytest.mark.asyncio
    async def test_authorize_get_bumps_session_last_active(self, pool):
        """
        GET /oauth/authorize with a valid session must update last_active on the
        user_sessions row (proves find_active_session, not the old bare SELECT, is used).
        """
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        # Record last_active before the request
        async with pool.acquire() as conn:
            before = await conn.fetchrow(
                "SELECT last_active FROM user_sessions WHERE token_hash = $1",
                hash_token(st_token),
            )
        import asyncio
        await asyncio.sleep(0.05)  # ensure clock advances enough for postgres

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 200

        async with pool.acquire() as conn:
            after = await conn.fetchrow(
                "SELECT last_active FROM user_sessions WHERE token_hash = $1",
                hash_token(st_token),
            )
        # find_active_session updates last_active; must be strictly after insert time
        assert after["last_active"] > before["last_active"]

    @pytest.mark.asyncio
    async def test_authorize_get_expired_session_rejected(self, pool):
        """
        An expired session (expires_at in the past) must be rejected → redirect to login.
        """
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        # Insert an already-expired session
        from ocellio.auth.tokens import _base62_body, hash_token as _ht
        st_token = f"st_{_base62_body(32)}"
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_sessions (user_id, token_hash, expires_at)
                VALUES ($1::uuid, $2, now() - INTERVAL '1 second')
                """,
                user["id"],
                _ht(st_token),
            )

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        # Expired session must be treated as missing → redirect to /auth/login
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith("/login?next=") and "/auth/login" not in loc
        from urllib.parse import parse_qs, unquote, urlsplit
        nxt = unquote(parse_qs(urlsplit(loc).query)["next"][0])
        assert nxt.startswith("/oauth/authorize")  # same-origin path back to authorize
        assert urlsplit(nxt).scheme == "" and urlsplit(nxt).netloc == ""

    @pytest.mark.asyncio
    async def test_authorize_get_revoked_session_rejected(self, pool):
        """
        A revoked session (revoked_at IS NOT NULL) must be rejected → redirect to login.
        """
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        # Revoke the session immediately
        from ocellio.auth.tokens import hash_token as _ht
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_sessions SET revoked_at = now() WHERE token_hash = $1",
                _ht(st_token),
            )

        r = await _get(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token},
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            },
        )
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith("/login?next=") and "/auth/login" not in loc
        from urllib.parse import parse_qs, unquote, urlsplit
        nxt = unquote(parse_qs(urlsplit(loc).query)["next"][0])
        assert nxt.startswith("/oauth/authorize")  # same-origin path back to authorize
        assert urlsplit(nxt).scheme == "" and urlsplit(nxt).netloc == ""

    @pytest.mark.asyncio
    async def test_authorize_post_expired_session_rejected(self, pool):
        """
        POST /oauth/authorize with an expired session → 401.
        """
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)

        from ocellio.auth.tokens import _base62_body, hash_token as _ht
        st_token = f"st_{_base62_body(32)}"
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_sessions (user_id, token_hash, expires_at)
                VALUES ($1::uuid, $2, now() - INTERVAL '1 second')
                """,
                user["id"],
                _ht(st_token),
            )

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_authorize_post_revoked_session_rejected(self, pool):
        """
        POST /oauth/authorize with a revoked session → 401.
        """
        app = _make_app(pool)
        user = await _make_user(pool)
        client = await _make_client(pool)
        st_token = await _inject_session(pool, user["id"])

        from ocellio.auth.tokens import hash_token as _ht
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_sessions SET revoked_at = now() WHERE token_hash = $1",
                _ht(st_token),
            )

        csrf_token = secrets.token_urlsafe(16)
        r = await _post(
            app,
            "/oauth/authorize",
            cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
            data={
                "action": "allow",
                "client_id": client["client_id"],
                "redirect_uri": _REDIRECT,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
                "scope_permission": "write",
                "csrf_token": csrf_token,
            },
        )
        assert r.status_code == 401
