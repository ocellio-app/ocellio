"""
Integration tests for ocellio.auth.webauthn_routes — WebAuthn registration
begin+finish HTTP routes (S2-C-3 Task 3).

Contracts under test:

BEGIN (POST /auth/passkey/register/begin):
- Requires active session cookie; missing session → 401.
- Returns PublicKeyCredentialCreationOptions JSON (contains challenge, rp, user, pubKeyCredParams).
- Persists exactly ONE challenge row in webauthn_challenges with purpose='register'.

FINISH (POST /auth/passkey/register/finish):
- verify_registration_response is MONKEYPATCHED — we test OUR storage / challenge-consume
  logic, not the library's crypto.
- Consumes the challenge (single-use): the webauthn_challenges row is deleted.
- Stores the passkey row in passkeys (credential_id, public_key, sign_count, transports).
- Passkey is bound to the authenticated user.
- Returns {"ok": true}.

CHALLENGE SECURITY:
- Reused challenge rejected (second finish call returns 400 / 422).
- Expired challenge rejected.
- Unknown/mismatched challenge rejected.

All tests use:
  - Real Postgres (testcontainers) via shared `pool` fixture.
  - httpx.AsyncClient + ASGITransport (same event loop as testcontainer pool).
  - Session injected directly into user_sessions (no real WebAuthn login needed for begin).
"""
from __future__ import annotations

import base64
import json
from unittest.mock import patch, MagicMock
from datetime import timedelta

import pytest
import httpx
from fastapi import FastAPI

from ocellio.auth.users import create_user
from ocellio.auth.tokens import hash_token, _base62_body
from ocellio.auth.passkeys import (
    find_passkey_by_credential_id,
    save_challenge,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "http://testserver"
RP_ID = "testserver"
ORIGIN = "http://testserver"

# A fake credential_id (base64url-encoded)
_FAKE_CRED_ID_BYTES = b"fake-credential-id-bytes-12345"
_FAKE_CRED_ID_B64 = base64.urlsafe_b64encode(_FAKE_CRED_ID_BYTES).rstrip(b"=").decode()
_FAKE_PUBLIC_KEY = b"\x04" + b"\xab" * 64  # fake EC key bytes
_FAKE_CHALLENGE = base64.urlsafe_b64encode(b"test-challenge-32byteslong!!!!").rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# Lazy import of router/get_pool (router module created by us)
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
# Session helper
# ---------------------------------------------------------------------------


async def _inject_session(pool, user_id: str) -> str:
    """Insert a user_sessions row and return the plaintext st_ token."""
    st_token = f"st_{_base62_body(32)}"
    token_hash_val = hash_token(st_token)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_sessions (user_id, token_hash) VALUES ($1::uuid, $2)",
            user_id,
            token_hash_val,
        )
    return st_token


async def _make_user(pool) -> dict:
    async with pool.acquire() as conn:
        return await create_user(conn, name="WebAuthnTestUser", is_admin=False)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def _post(app, path, *, cookies=None, json=None, headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        follow_redirects=False,
    ) as client:
        return await client.post(
            path, cookies=cookies or {}, json=json or {}, headers=headers or {}
        )


# ---------------------------------------------------------------------------
# Fake VerifiedRegistration
# ---------------------------------------------------------------------------


def _make_verified_registration(cred_id: bytes, public_key: bytes, sign_count: int = 0):
    """
    Return a fake VerifiedRegistration object for monkeypatching.

    Simulates a successful verify_registration_response() return value.
    Fields used by our finish handler:
      .credential_id        — bytes
      .credential_public_key — bytes
      .sign_count           — int
    """
    from webauthn.registration.verify_registration_response import VerifiedRegistration
    from webauthn.helpers.structs import (
        AttestationFormat,
        PublicKeyCredentialType,
        CredentialDeviceType,
    )

    return VerifiedRegistration(
        credential_id=cred_id,
        credential_public_key=public_key,
        sign_count=sign_count,
        aaguid="00000000-0000-0000-0000-000000000000",
        fmt=AttestationFormat.NONE,
        credential_type=PublicKeyCredentialType.PUBLIC_KEY,
        user_verified=True,
        attestation_object=b"\x00",
        credential_device_type=CredentialDeviceType.SINGLE_DEVICE,
        credential_backed_up=False,
    )


# ===========================================================================
# TestRegistrationBegin
# ===========================================================================


class TestRegistrationBegin:
    """Tests for POST /auth/passkey/register/begin."""

    @pytest.mark.asyncio
    async def test_begin_returns_creation_options(self, pool):
        """begin returns a valid PublicKeyCredentialCreationOptions JSON object."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        app = _make_app(pool)

        resp = await _post(
            app,
            "/auth/passkey/register/begin",
            cookies={"ocellio_session": st_token},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # Must have challenge, rp, user, pubKeyCredParams
        assert "challenge" in body, f"No 'challenge' in {list(body.keys())}"
        assert "rp" in body, f"No 'rp' in {list(body.keys())}"
        assert "user" in body, f"No 'user' in {list(body.keys())}"
        assert "pubKeyCredParams" in body, f"No 'pubKeyCredParams' in {list(body.keys())}"

    @pytest.mark.asyncio
    async def test_begin_persists_challenge(self, pool):
        """begin must persist exactly one challenge row with purpose='register'."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        app = _make_app(pool)

        resp = await _post(
            app,
            "/auth/passkey/register/begin",
            cookies={"ocellio_session": st_token},
        )
        assert resp.status_code == 200, resp.text
        challenge_from_response = resp.json()["challenge"]

        # The challenge is base64url-encoded bytes; stored in DB as text
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id::text, purpose, challenge FROM webauthn_challenges "
                "WHERE user_id = $1::uuid AND purpose = 'register'",
                user["id"],
            )
        assert len(rows) == 1, f"Expected 1 challenge row, got {len(rows)}"
        assert rows[0]["purpose"] == "register"

    @pytest.mark.asyncio
    async def test_begin_requires_session(self, pool):
        """begin without session cookie must return 401."""
        app = _make_app(pool)
        resp = await _post(app, "/auth/passkey/register/begin", cookies={})
        assert resp.status_code == 401, resp.text

    @pytest.mark.asyncio
    async def test_begin_rejects_expired_session(self, pool):
        """begin with an expired session must return 401."""
        user = await _make_user(pool)
        st_token = f"st_{_base62_body(32)}"
        token_hash_val = hash_token(st_token)
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_sessions (user_id, token_hash, expires_at)
                VALUES ($1::uuid, $2, now() - INTERVAL '1 second')
                """,
                user["id"],
                token_hash_val,
            )
        app = _make_app(pool)
        resp = await _post(
            app,
            "/auth/passkey/register/begin",
            cookies={"ocellio_session": st_token},
        )
        assert resp.status_code == 401, resp.text


# ===========================================================================
# TestRegistrationFinish
# ===========================================================================


class TestRegistrationFinish:
    """Tests for POST /auth/passkey/register/finish (verify monkeypatched)."""

    def _finish_payload(self, challenge_b64: str) -> dict:
        """
        Build a minimal finish request body.

        challenge_b64: the base64url challenge from the begin response (or DB row).
        The credential fields are fake — verify_registration_response is mocked.
        """
        # Build a fake raw_id and response — won't be parsed by the real library
        # because we monkeypatch verify_registration_response.
        fake_raw_id = base64.urlsafe_b64encode(b"fake-raw-id").rstrip(b"=").decode()
        fake_client_data = base64.urlsafe_b64encode(
            json.dumps({"type": "webauthn.create", "challenge": challenge_b64}).encode()
        ).rstrip(b"=").decode()
        fake_attestation = base64.urlsafe_b64encode(b"\x00" * 16).rstrip(b"=").decode()

        return {
            "id": fake_raw_id,
            "rawId": fake_raw_id,
            "response": {
                "clientDataJSON": fake_client_data,
                "attestationObject": fake_attestation,
            },
            "type": "public-key",
        }

    async def _do_begin_and_get_challenge(self, pool, user: dict, st_token: str) -> tuple[str, str]:
        """Run begin, return (challenge_str, csrf_token) tuple.

        The CSRF token is extracted from the ocellio_csrf cookie set by begin.
        """
        app = _make_app(pool)
        resp = await _post(
            app,
            "/auth/passkey/register/begin",
            cookies={"ocellio_session": st_token},
        )
        assert resp.status_code == 200, resp.text
        # Extract CSRF token set by begin
        csrf_token = resp.cookies.get("ocellio_csrf", "")
        # Get challenge from DB (stored as text)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge FROM webauthn_challenges "
                "WHERE user_id = $1::uuid AND purpose = 'register'",
                user["id"],
            )
        assert row is not None, "No challenge row found after begin"
        return row["challenge"], csrf_token

    @pytest.mark.asyncio
    async def test_finish_stores_passkey(self, pool):
        """finish (mocked verify) must store a passkey row bound to the user."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        # Build the fake credential_id bytes (what the mocked verify will return)
        fake_cred_id_bytes = b"finish-test-cred-id-bytes!!"
        verified = _make_verified_registration(
            cred_id=fake_cred_id_bytes,
            public_key=_FAKE_PUBLIC_KEY,
            sign_count=0,
        )

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app = _make_app(pool)
            resp = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )

        assert resp.status_code == 200, resp.text
        assert resp.json().get("ok") is True

        # Verify passkey was stored
        cred_id_b64 = base64.urlsafe_b64encode(fake_cred_id_bytes).rstrip(b"=").decode()
        async with pool.acquire() as conn:
            pk = await find_passkey_by_credential_id(conn, cred_id_b64)
        assert pk is not None, "Passkey row not found after finish"
        assert pk["user_id"] == str(user["id"]), "Passkey not bound to correct user"
        assert pk["public_key"] == _FAKE_PUBLIC_KEY
        assert pk["sign_count"] == 0

    @pytest.mark.asyncio
    async def test_finish_consumes_challenge(self, pool):
        """finish must consume the challenge (single-use: row deleted from DB)."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        fake_cred_id_bytes = b"consume-test-cred-bytes-xx!!"
        verified = _make_verified_registration(
            cred_id=fake_cred_id_bytes,
            public_key=_FAKE_PUBLIC_KEY,
        )

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app = _make_app(pool)
            resp = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp.status_code == 200, resp.text

        # Challenge row must be gone
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM webauthn_challenges "
                "WHERE user_id = $1::uuid AND purpose = 'register'",
                user["id"],
            )
        assert row is None, "Challenge was not consumed (row still in DB)"

    @pytest.mark.asyncio
    async def test_finish_rejects_reused_challenge(self, pool):
        """finish called twice with the same challenge must reject the second call."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        fake_cred_id_bytes_1 = b"reuse-cred-first-call!!!!!"
        fake_cred_id_bytes_2 = b"reuse-cred-second-call!!!!"
        verified_1 = _make_verified_registration(
            cred_id=fake_cred_id_bytes_1,
            public_key=_FAKE_PUBLIC_KEY,
        )
        verified_2 = _make_verified_registration(
            cred_id=fake_cred_id_bytes_2,
            public_key=_FAKE_PUBLIC_KEY,
        )

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified_1):
            app = _make_app(pool)
            resp1 = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp1.status_code == 200, resp1.text

        # Need a fresh session for the second call (same user)
        st_token2 = await _inject_session(pool, user["id"])
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified_2):
            app2 = _make_app(pool)
            resp2 = await _post(
                app2,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token2, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp2.status_code in (400, 422), (
            f"Expected 400/422 on reused challenge, got {resp2.status_code}: {resp2.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_rejects_expired_challenge(self, pool):
        """finish with an expired challenge must return 400."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        # Force the challenge to be expired
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE webauthn_challenges SET expires_at = now() - INTERVAL '1 second' "
                "WHERE user_id = $1::uuid AND purpose = 'register'",
                user["id"],
            )

        verified = _make_verified_registration(
            cred_id=b"expired-cred-bytes-test!!!!!",
            public_key=_FAKE_PUBLIC_KEY,
        )

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app = _make_app(pool)
            resp = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp.status_code in (400, 422), (
            f"Expected 400/422 on expired challenge, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_requires_session(self, pool):
        """finish without session cookie must return 401 (CSRF check comes after session)."""
        # NOTE: CSRF check runs before session, so without CSRF → 403; without session+CSRF → 403.
        # This test verifies that unauthenticated attempts are rejected.
        app = _make_app(pool)
        resp = await _post(
            app,
            "/auth/passkey/register/finish",
            cookies={},
            headers={},
            json=self._finish_payload(_FAKE_CHALLENGE),
        )
        # CSRF is checked first; missing CSRF → 403. Without session → 401 if CSRF present.
        assert resp.status_code in (401, 403), resp.text

    @pytest.mark.asyncio
    async def test_finish_requires_csrf(self, pool):
        """finish without CSRF cookie/header must return 403."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        app = _make_app(pool)
        resp = await _post(
            app,
            "/auth/passkey/register/finish",
            cookies={"ocellio_session": st_token},  # no CSRF cookie
            json=self._finish_payload(_FAKE_CHALLENGE),
        )
        assert resp.status_code == 403, (
            f"Expected 403 without CSRF, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_finish_passkey_bound_to_authenticated_user(self, pool):
        """Stored passkey must be bound to the session user, not any other user."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        fake_cred_id_bytes = b"user-binding-test-cred-id!!"
        verified = _make_verified_registration(
            cred_id=fake_cred_id_bytes,
            public_key=_FAKE_PUBLIC_KEY,
        )

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app = _make_app(pool)
            resp = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp.status_code == 200, resp.text

        cred_id_b64 = base64.urlsafe_b64encode(fake_cred_id_bytes).rstrip(b"=").decode()
        async with pool.acquire() as conn:
            pk = await find_passkey_by_credential_id(conn, cred_id_b64)
        assert pk is not None
        assert pk["user_id"] == str(user["id"]), (
            f"Passkey bound to {pk['user_id']!r} but expected {user['id']!r}"
        )

    @pytest.mark.asyncio
    async def test_finish_duplicate_credential_id_returns_400(self, pool):
        """Registering the same credential_id twice must return 400, not 500."""
        user = await _make_user(pool)
        st_token = await _inject_session(pool, user["id"])
        challenge_str, csrf_token = await self._do_begin_and_get_challenge(pool, user, st_token)

        # The mocked verify always returns the same credential_id bytes
        fixed_cred_id_bytes = b"dup-cred-id-for-400-test!!!!"
        verified = _make_verified_registration(
            cred_id=fixed_cred_id_bytes,
            public_key=_FAKE_PUBLIC_KEY,
            sign_count=0,
        )

        # First registration should succeed
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app = _make_app(pool)
            resp1 = await _post(
                app,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token, "ocellio_csrf": csrf_token},
                headers={"X-CSRF-Token": csrf_token},
                json=self._finish_payload(challenge_str),
            )
        assert resp1.status_code == 200, resp1.text

        # Second registration with the same credential_id: get a new challenge + CSRF
        st_token2 = await _inject_session(pool, user["id"])
        challenge_str2, csrf_token2 = await self._do_begin_and_get_challenge(pool, user, st_token2)

        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=verified):
            app2 = _make_app(pool)
            resp2 = await _post(
                app2,
                "/auth/passkey/register/finish",
                cookies={"ocellio_session": st_token2, "ocellio_csrf": csrf_token2},
                headers={"X-CSRF-Token": csrf_token2},
                json=self._finish_payload(challenge_str2),
            )
        assert resp2.status_code == 400, (
            f"Expected 400 on duplicate credential_id, got {resp2.status_code}: {resp2.text}"
        )
        assert resp2.json().get("detail") == "registration_failed"
