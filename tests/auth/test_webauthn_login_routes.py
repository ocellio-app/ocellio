"""
Integration tests for WebAuthn login begin+finish HTTP routes (S2-C-3 Task 4).

POST /auth/passkey/login/begin:
- Returns PublicKeyCredentialRequestOptions JSON (challenge, rpId, allowCredentials...).
- Persists exactly ONE challenge row in webauthn_challenges with purpose='login'.
- No session required (unauthenticated user initiates login).
- Unknown email → still returns 200 with generic options (no user enumeration).

POST /auth/passkey/login/finish:
- verify_authentication_response is MONKEYPATCHED (we test OUR logic, not crypto).
- Consumes the challenge (single-use: row deleted from DB).
- Verifies assertion against STORED public key.
- Enforces monotonic sign_count: new <= stored (when stored>0) → 400.
- Creates a NEW session (no fixation), sets httpOnly+Secure+SameSite=Lax cookie.
- Returns {"ok": true}.

SECURITY:
- Replayed/expired challenge → 400.
- Non-monotonic sign_count → 400.
- Unknown credential_id → 400 (uniform error — no user enumeration).

All tests use:
  - Real Postgres (testcontainers) via shared `pool` fixture.
  - httpx.AsyncClient + ASGITransport (same event loop as testcontainer pool).
  - Session NOT required for begin/finish (this IS the login flow).
  - Passkeys seeded directly via passkeys repo helpers.
"""
from __future__ import annotations

import base64
import json
from unittest.mock import patch
from datetime import timedelta

import pytest
import httpx
from fastapi import FastAPI

from ocellio.auth.users import create_user
from ocellio.auth.tokens import hash_token
from ocellio.auth.passkeys import (
    save_challenge,
    store_passkey,
    find_passkey_by_credential_id,
)
from ocellio.auth.sessions import COOKIE_NAME

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "http://testserver"
RP_ID = "testserver"
ORIGIN = "http://testserver"

_FAKE_CRED_ID_BYTES = b"login-test-cred-id-bytes-123456"
_FAKE_CRED_ID_B64 = base64.urlsafe_b64encode(_FAKE_CRED_ID_BYTES).rstrip(b"=").decode()
_FAKE_PUBLIC_KEY = b"\x04" + b"\xab" * 64  # fake EC key bytes


# ---------------------------------------------------------------------------
# Lazy import of router / get_pool
# ---------------------------------------------------------------------------


def _import_router():
    from ocellio.auth.webauthn_routes import router, get_pool
    return router, get_pool


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _make_app(pool) -> FastAPI:
    router, get_pool = _import_router()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_pool] = lambda: pool
    return app


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _make_user(pool, email: str | None = None) -> dict:
    async with pool.acquire() as conn:
        return await create_user(
            conn,
            name="LoginTestUser",
            is_admin=False,
            email=email,
        )


async def _make_passkey(pool, user_id: str, *, credential_id_bytes: bytes = _FAKE_CRED_ID_BYTES,
                        sign_count: int = 0) -> dict:
    """Insert a passkey row and return its dict."""
    cred_id_b64 = base64.urlsafe_b64encode(credential_id_bytes).rstrip(b"=").decode()
    async with pool.acquire() as conn:
        return await store_passkey(
            conn,
            user_id=user_id,
            credential_id=cred_id_b64,
            public_key=_FAKE_PUBLIC_KEY,
            sign_count=sign_count,
            transports=["internal"],
        )


async def _inject_challenge(pool, user_id: str, challenge: str, *, kind: str = "login",
                            ttl: timedelta | None = None) -> None:
    """Insert a webauthn_challenges row directly."""
    async with pool.acquire() as conn:
        await save_challenge(conn, user_id, challenge, kind, ttl=ttl)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def _post(app, path, *, cookies=None, json_body=None, headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        return await client.post(
            path, cookies=cookies or {}, json=json_body or {}, headers=headers or {}
        )


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# Fake VerifiedAuthentication
# ---------------------------------------------------------------------------


def _make_verified_authentication(new_sign_count: int = 1):
    """
    Return a fake VerifiedAuthentication for monkeypatching verify_authentication_response.

    Fields used by our login/finish handler:
      .new_sign_count — int
      .credential_id  — bytes  (NOT present on VerifiedAuthentication; handled via response body)
    """
    from webauthn.authentication.verify_authentication_response import VerifiedAuthentication

    return VerifiedAuthentication(
        credential_id=_FAKE_CRED_ID_BYTES,
        new_sign_count=new_sign_count,
        credential_backed_up=False,
        credential_device_type="single_device",
        user_verified=True,
    )


# ---------------------------------------------------------------------------
# Finish payload builder
# ---------------------------------------------------------------------------


def _finish_payload(challenge_b64: str, cred_id_b64: str | None = None) -> dict:
    """
    Build a minimal login/finish request body.

    challenge_b64: base64url challenge string that was persisted at begin.
    cred_id_b64: base64url credential id to include in the response body.
    """
    cid = cred_id_b64 or _FAKE_CRED_ID_B64
    fake_client_data = _b64url_encode(
        json.dumps({
            "type": "webauthn.get",
            "challenge": challenge_b64,
        }).encode()
    )
    fake_auth_data = _b64url_encode(b"\x00" * 37)
    fake_sig = _b64url_encode(b"\x01" * 64)

    return {
        "id": cid,
        "rawId": cid,
        "response": {
            "clientDataJSON": fake_client_data,
            "authenticatorData": fake_auth_data,
            "signature": fake_sig,
        },
        "type": "public-key",
    }


# ===========================================================================
# TestLoginBegin
# ===========================================================================


class TestLoginBegin:
    """Tests for POST /auth/passkey/login/begin (usernameless / discoverable)."""

    @pytest.mark.asyncio
    async def test_begin_returns_request_options_without_email(self, pool):
        """begin needs NO email/body and returns RequestOptions JSON."""
        app = _make_app(pool)
        resp = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "challenge" in body, f"No 'challenge' in {list(body.keys())}"
        # Usernameless: no allowCredentials enumerated (empty or absent).
        assert not body.get("allowCredentials")

    @pytest.mark.asyncio
    async def test_begin_persists_unbound_login_challenge(self, pool):
        """begin persists exactly one challenge row with purpose='login' and user_id NULL."""
        app = _make_app(pool)
        resp = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp.status_code == 200, resp.text

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, purpose FROM webauthn_challenges WHERE purpose = 'login'")
        assert len(rows) == 1, f"Expected 1 login challenge row, got {len(rows)}"
        assert rows[0]["user_id"] is None, "Login challenge must be unbound (user_id NULL)"

    @pytest.mark.asyncio
    async def test_begin_has_its_own_per_ip_budget(self, pool, monkeypatch):
        """AUTH-06: begin is unauthenticated and writes a row, so it is
        rate-limited per IP; over the budget it answers 429 and writes nothing.
        One audit event per IP and window, not one per blocked request."""
        from ocellio.auth import webauthn_routes as wr
        from ocellio.auth.rate_limit import InProcessRateLimiter
        monkeypatch.setattr(wr, "_BEGIN_LIMIT",
                            InProcessRateLimiter(3, 600.0, count_blocked=False))
        app = _make_app(pool)
        codes = [(await _post(app, "/auth/passkey/login/begin", json_body={})).status_code
                 for _ in range(6)]
        assert codes == [200, 200, 200, 429, 429, 429]
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT count(*) FROM webauthn_challenges WHERE purpose = 'login'") == 3
            hits = await conn.fetchval(
                "SELECT count(*) FROM auth_events WHERE event_type = 'rate_limit_hit' "
                "AND detail->>'endpoint' = 'passkey_login_begin'")
        assert hits == 1

    @pytest.mark.asyncio
    async def test_expired_challenges_are_dropped_on_the_next_insert(self, pool):
        """AUTH-06: unused challenges expire but were never deleted; every new
        challenge now drops expired ones, so the table cannot grow without bound."""
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO webauthn_challenges (user_id, purpose, challenge, expires_at) "
                "SELECT NULL, 'login', 'old-' || g, now() - interval '1 hour' "
                "FROM generate_series(1, 50) g")
        app = _make_app(pool)
        resp = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp.status_code == 200
        async with pool.acquire() as conn:
            left = await conn.fetchval(
                "SELECT count(*) FROM webauthn_challenges WHERE expires_at < now()")
            fresh = await conn.fetchval(
                "SELECT count(*) FROM webauthn_challenges WHERE expires_at >= now()")
        assert left == 0 and fresh == 1

    @pytest.mark.asyncio
    async def test_begin_no_user_enumeration(self, pool):
        """begin never takes an identifier, so it cannot enumerate users."""
        app = _make_app(pool)
        r1 = await _post(app, "/auth/passkey/login/begin", json_body={})
        r2 = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert r1.status_code == 200 and r2.status_code == 200


# ===========================================================================
# TestLoginFinish
# ===========================================================================


class TestLoginFinish:
    """Tests for POST /auth/passkey/login/finish (verify_authentication_response monkeypatched)."""

    async def _setup(self, pool, *, sign_count: int = 0,
                     email: str = "login-finish@test.dev"):
        """Create user + passkey + challenge; return (user, challenge_b64)."""
        user = await _make_user(pool, email=email)
        await _make_passkey(pool, user["id"], sign_count=sign_count)

        # Get the unbound challenge from begin (usernameless: no email/body)
        app = _make_app(pool)
        resp = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp.status_code == 200, resp.text

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge FROM webauthn_challenges WHERE purpose = 'login'")
        assert row is not None, "No challenge after begin"
        return user, row["challenge"]

    @pytest.mark.asyncio
    async def test_finish_creates_session(self, pool):
        """finish (mocked verify) must create a new user_sessions row."""
        user, challenge = await self._setup(pool, email="finish-session@test.dev")
        app = _make_app(pool)

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )

        assert resp.status_code == 200, resp.text
        assert resp.json().get("ok") is True

        # Verify a session row was created for this user
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, user_id::text FROM user_sessions WHERE user_id = $1::uuid",
                user["id"],
            )
        assert row is not None, "No session row created after login/finish"
        assert str(row["user_id"]) == str(user["id"])

    @pytest.mark.asyncio
    async def test_finish_sets_httponly_cookie(self, pool):
        """finish must set an httpOnly, Secure, SameSite=Lax session cookie."""
        user, challenge = await self._setup(pool, email="finish-cookie@test.dev")
        app = _make_app(pool)

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )

        assert resp.status_code == 200, resp.text

        # Cookie must be set
        assert COOKIE_NAME in resp.cookies, (
            f"'{COOKIE_NAME}' cookie missing from response. Cookies: {dict(resp.cookies)}"
        )
        cookie_val = resp.cookies[COOKIE_NAME]
        assert cookie_val.startswith("st_"), (
            f"Session cookie value must start with 'st_', got: {cookie_val!r}"
        )

        # Verify the cookie is stored as a hash in the DB (only hash stored — locked contract)
        token_hash = hash_token(cookie_val)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM user_sessions WHERE token_hash = $1", token_hash
            )
        assert row is not None, "Session cookie hash not found in user_sessions"

        # Fix I: assert raw Set-Cookie attributes: HttpOnly, Secure, SameSite=Lax
        raw_set_cookie = resp.headers.get("set-cookie", "")
        assert raw_set_cookie, "No Set-Cookie header on login/finish response"
        raw_lower = raw_set_cookie.lower()
        assert "httponly" in raw_lower, (
            f"HttpOnly missing from Set-Cookie: {raw_set_cookie!r}"
        )
        assert "secure" in raw_lower, (
            f"Secure missing from Set-Cookie: {raw_set_cookie!r}"
        )
        assert "samesite=lax" in raw_lower, (
            f"SameSite=Lax missing from Set-Cookie: {raw_set_cookie!r}"
        )

    @pytest.mark.asyncio
    async def test_finish_remembers_the_signin_method(self, pool):
        """Task 06b18320 (decision 1A): after a passkey sign-in this browser
        remembers the account's sign-in method for the login page."""
        user, challenge = await self._setup(pool, email="finish-signin@test.dev")
        app = _make_app(pool)
        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(app, "/auth/passkey/login/finish",
                               json_body=_finish_payload(challenge))
        assert resp.status_code == 200, resp.text
        assert resp.cookies.get("ocellio_signin") == "passkey_first"

    @pytest.mark.asyncio
    async def test_finish_bumps_sign_count(self, pool):
        """finish must update the passkey's sign_count to the new value."""
        user, challenge = await self._setup(pool, sign_count=5, email="finish-signcount@test.dev")
        app = _make_app(pool)

        new_count = 6
        verified = _make_verified_authentication(new_sign_count=new_count)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )

        assert resp.status_code == 200, resp.text

        async with pool.acquire() as conn:
            pk = await find_passkey_by_credential_id(conn, _FAKE_CRED_ID_B64)
        assert pk is not None
        assert pk["sign_count"] == new_count, (
            f"sign_count not bumped: expected {new_count}, got {pk['sign_count']}"
        )

    @pytest.mark.asyncio
    async def test_finish_consumes_challenge(self, pool):
        """finish must consume the challenge (row deleted from DB)."""
        user, challenge = await self._setup(pool, email="finish-consume@test.dev")
        app = _make_app(pool)

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )

        assert resp.status_code == 200, resp.text

        # Challenge row must be gone
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM webauthn_challenges WHERE purpose = 'login'")
        assert row is None, "Challenge was not consumed (row still in DB)"

    @pytest.mark.asyncio
    async def test_finish_rejects_replayed_challenge(self, pool):
        """finish called twice with the same challenge → second call returns 400."""
        user, challenge = await self._setup(pool, email="finish-replay@test.dev")
        app = _make_app(pool)

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp1 = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )
        assert resp1.status_code == 200, resp1.text

        # Need a new passkey begin to get a new challenge (first is consumed)
        # But try replaying the OLD challenge — must fail
        verified2 = _make_verified_authentication(new_sign_count=2)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified2):
            resp2 = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),  # same old challenge
            )
        assert resp2.status_code in (400, 422), (
            f"Expected 400/422 on replayed challenge, got {resp2.status_code}: {resp2.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_rejects_expired_challenge(self, pool):
        """finish with an expired challenge must return 400."""
        user, challenge = await self._setup(pool, email="finish-expired@test.dev")

        # Force the (unbound) login challenge to be expired
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE webauthn_challenges SET expires_at = now() - INTERVAL '1 second' "
                "WHERE purpose = 'login'")

        app = _make_app(pool)
        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )
        assert resp.status_code in (400, 422), (
            f"Expected 400/422 on expired challenge, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_rejects_non_monotonic_sign_count(self, pool):
        """finish must reject assertion where new sign_count <= stored (when stored > 0)."""
        user, challenge = await self._setup(
            pool, sign_count=10, email="finish-nonmono@test.dev"
        )
        app = _make_app(pool)

        # new_sign_count=5 is <= stored=10 → must be rejected
        verified = _make_verified_authentication(new_sign_count=5)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )
        assert resp.status_code in (400, 422), (
            f"Expected 400/422 on non-monotonic sign_count, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_rejects_unknown_credential(self, pool):
        """finish with a credential_id not in DB → 400 (uniform error)."""
        user = await _make_user(pool, email="finish-unknown-cred@test.dev")

        # Inject a challenge directly (no begin needed, we're testing finish logic)
        fake_challenge = _b64url_encode(b"fake-challenge-for-unknown-cred!!")
        await _inject_challenge(pool, user["id"], fake_challenge)

        app = _make_app(pool)

        # Use a credential_id that doesn't exist in passkeys table
        unknown_cred_id_bytes = b"this-cred-does-not-exist-!!!!!!!"
        unknown_cred_id_b64 = _b64url_encode(unknown_cred_id_bytes)

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(fake_challenge, cred_id_b64=unknown_cred_id_b64),
            )
        assert resp.status_code in (400, 422), (
            f"Expected 400/422 on unknown credential, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_no_session_fixation(self, pool):
        """Each successful login creates a NEW session token (no session fixation)."""
        user, challenge1 = await self._setup(pool, email="finish-fixation@test.dev")

        # Do first login
        app = _make_app(pool)
        verified1 = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified1):
            resp1 = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge1),
            )
        assert resp1.status_code == 200
        cookie1 = resp1.cookies.get(COOKIE_NAME, "")

        # Do a fresh begin to get a new (unbound) challenge
        resp_begin2 = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp_begin2.status_code == 200
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge FROM webauthn_challenges "
                "WHERE purpose = 'login' ORDER BY expires_at DESC LIMIT 1")
        assert row is not None
        challenge2 = row["challenge"]

        verified2 = _make_verified_authentication(new_sign_count=2)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified2):
            resp2 = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge2),
            )
        assert resp2.status_code == 200
        cookie2 = resp2.cookies.get(COOKIE_NAME, "")

        # The two session tokens must be different (no fixation)
        assert cookie1 != cookie2, (
            "Session token must be freshly issued on each login (no session fixation)"
        )


# ===========================================================================
# TestLogout
# ===========================================================================


class TestLogout:
    """Tests for POST /auth/logout (Fix H)."""

    async def _login(self, pool, *, email: str) -> tuple[str, str]:
        """Create a user+passkey, run login/finish, return (session_token, user_id)."""
        user = await _make_user(pool, email=email)
        await _make_passkey(pool, user["id"])

        app = _make_app(pool)
        resp_begin = await _post(app, "/auth/passkey/login/begin", json_body={})
        assert resp_begin.status_code == 200, resp_begin.text

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge FROM webauthn_challenges WHERE purpose = 'login'")
        assert row is not None
        challenge = row["challenge"]

        verified = _make_verified_authentication(new_sign_count=1)
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            resp_finish = await _post(
                app,
                "/auth/passkey/login/finish",
                json_body=_finish_payload(challenge),
            )
        assert resp_finish.status_code == 200, resp_finish.text
        session_token = resp_finish.cookies.get(COOKIE_NAME, "")
        assert session_token.startswith("st_"), "Expected st_ session token"
        return session_token, str(user["id"])

    @pytest.mark.asyncio
    async def test_logout_revokes_session(self, pool):
        """After logout, the session cookie no longer resolves (Fix H)."""
        from ocellio.auth.sessions import find_active_session
        from ocellio.auth.csrf import generate_csrf_token

        session_token, user_id = await self._login(pool, email="logout-test@test.dev")

        # Generate a CSRF token for the logout request
        csrf_token = generate_csrf_token()
        app = _make_app(pool)

        resp = await _post(
            app,
            "/auth/logout",
            cookies={"ocellio_session": session_token, "ocellio_csrf": csrf_token},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json().get("ok") is True

        # Session must no longer be active
        async with pool.acquire() as conn:
            result = await find_active_session(conn, session_token)
        assert result is None, "Session still resolves after logout"

    @pytest.mark.asyncio
    async def test_logout_requires_csrf(self, pool):
        """Logout without CSRF header must return 403."""
        session_token, _ = await self._login(pool, email="logout-csrf@test.dev")
        app = _make_app(pool)

        resp = await _post(
            app,
            "/auth/logout",
            cookies={"ocellio_session": session_token},  # no CSRF cookie or header
        )
        assert resp.status_code == 403, (
            f"Expected 403 without CSRF on logout, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_logout_requires_session(self, pool):
        """Logout without a valid session must return 401 (with CSRF present)."""
        from ocellio.auth.csrf import generate_csrf_token
        csrf_token = generate_csrf_token()
        app = _make_app(pool)

        resp = await _post(
            app,
            "/auth/logout",
            cookies={"ocellio_csrf": csrf_token},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert resp.status_code == 401, (
            f"Expected 401 without session on logout, got {resp.status_code}: {resp.text}"
        )
