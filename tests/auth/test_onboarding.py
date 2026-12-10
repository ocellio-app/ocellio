"""
Integration tests for the v1-parity token-login + first-passkey enrollment
onboarding flow (port of plexus v1 src/routes/auth.ts).

Flow under test (v1 is the binding spec, rebranded):
  1. Admin creates a user + invitation token via the existing POST /users flow.
  2. POST /login with the token → 303 back to /login + server-side pending-auth
     (5 min, single-use; opaque pa_ cookie — ocellio keeps the state in the DB,
     v1 stored the raw user id in the cookie).
  3. GET /login with pending → 'enroll' mode (user has no passkeys yet).
  4. POST /auth/passkey/enroll/begin → creation options + 'enroll' challenge.
  5. POST /auth/passkey/enroll/finish → passkey stored, the invitation token is
     ROTATED (all old personal tokens revoked, fresh 'default' one minted), the
     new plaintext is returned exactly once, NO session is created, pending is
     consumed + cookie cleared.
  6. The user signs in again via the existing usernameless passkey login.

Negative contracts (v1 §11 error table, mapped):
  - Unknown/inactive token → uniform 401 "Sign-in failed."
  - Token login for a user WITH passkeys → v1 'passkey' confirm mode: pending
    is set, /login renders the confirm page (allowCredentials bound to the
    pending user), and only that user's credential completes the login — a
    token alone still never yields a session.
  - Empty token → 400; missing CSRF → 403; rate limit (5/10 min per IP) → 429.
  - Expired pending → initial mode; enroll endpoints → 401.
  - Pending alone cannot reach session-gated pages.
  - The rotated-away invitation token is dead.

WebAuthn library verification is monkeypatched (same software-authenticator
pattern as tests/auth/test_webauthn_routes.py) — we test OUR storage, pending,
rotation, and challenge-consume logic, not the library's crypto.
"""
from __future__ import annotations

import base64
import json
import re
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from ocellio.api import create_app
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import COOKIE_NAME, create_session
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import (
    create_personal_token,
    create_user,
    find_active_personal_token_by_hash,
)
from ocellio.embed.client import StubEmbedder

# https so Secure cookies (session/CSRF/pending) round-trip through the jar.
BASE_URL = "https://testserver"
PENDING_COOKIE = "ocellio_pending"
TOKEN_RE = re.compile(r"pt_[A-Za-z0-9]{32}")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def web_app(pool):
    app = create_app()  # no lifespan; inject state (S2-D pattern)
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    return app


@pytest.fixture
def client_factory(web_app):
    def _make(cookies=None):
        return httpx.AsyncClient(
            transport=ASGITransport(app=web_app),
            base_url=BASE_URL, cookies=cookies or {}, follow_redirects=False)
    return _make


@pytest.fixture(autouse=True)
def _reset_token_login_rate_limit():
    """Token login shares the per-IP login limiter with passkey login finish
    (one budget across the login surface). Clear it between tests — the shared
    test-client IP would otherwise accumulate 429s."""
    from ocellio.web.onboarding import _LOGIN_LIMIT
    _LOGIN_LIMIT._hits.clear()
    yield
    _LOGIN_LIMIT._hits.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_user_with_token(pool, *, name="Invitee", email=None,
                                is_admin=False) -> tuple[dict, str]:
    """Create a user + invitation pt_ token directly (same effect as the admin
    POST /users flow; the happy path exercises the real flow)."""
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name=name, is_admin=is_admin, email=email)
        await create_personal_token(
            conn, user_id=user["id"], token_hash=hash_token(plaintext),
            scope=Scope(permission="admin" if is_admin else "write",
                        contexts=None, kinds=None),
            label="default")
    return user, plaintext


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _client_data_create(challenge: str) -> str:
    payload = json.dumps({"type": "webauthn.create", "challenge": challenge,
                          "origin": "https://testserver"}).encode()
    return _b64url(payload)


def _client_data_get(challenge: str) -> str:
    payload = json.dumps({"type": "webauthn.get", "challenge": challenge,
                          "origin": "https://testserver"}).encode()
    return _b64url(payload)


def _fake_registration(cred_id: bytes = b"onboard-cred-bytes-1"):
    fake = MagicMock()
    fake.credential_id = cred_id
    fake.credential_public_key = b"\x04" + b"\xcd" * 64
    fake.sign_count = 0
    return fake


def _enroll_finish_body(challenge: str, cred_id: bytes = b"onboard-cred-bytes-1") -> dict:
    cid = _b64url(cred_id)
    return {"id": cid, "rawId": cid, "type": "public-key",
            "response": {"clientDataJSON": _client_data_create(challenge),
                         "attestationObject": "AA",
                         "transports": ["internal"]}}


async def _token_login(client, token: str):
    """POST the login form the way the rendered page does: GET /login first so
    the server-issued CSRF cookie is in the jar, then echo it in the form."""
    page = await client.get("/login")
    assert page.status_code == 200
    csrf = client.cookies.get(CSRF_COOKIE)
    assert csrf
    return await client.post("/login", data={"csrf_token": csrf, "token": token,
                                             "next": "/"})


async def _enroll_challenge(pool, user_id: str) -> str:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT challenge FROM webauthn_challenges "
            "WHERE user_id = $1::uuid AND purpose = 'enroll'", user_id)
    assert row is not None, "no 'enroll' challenge row after begin"
    return row["challenge"]


# ===========================================================================
# Happy path — the full v1 onboarding journey
# ===========================================================================


@pytest.mark.asyncio
async def test_full_onboarding_happy_path(pool, client_factory):
    # --- 1. Admin creates the user + invitation token via the EXISTING flow.
    async with pool.acquire() as conn:
        admin = await create_user(conn, name="Root", is_admin=True)
        admin_session = await create_session(conn, admin["id"])
    async with client_factory({COOKIE_NAME: admin_session, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={"csrf_token": "t", "name": "alice",
                                         "email": "alice@x.test", "role": "user",
                                         "permission": "write"})
        assert r.status_code == 303
        # Flash carries the plaintext token (shown once) — read it off the page.
        users_page = await c.get("/users")
    m = TOKEN_RE.search(users_page.text)
    assert m is not None, "invitation token not shown on /users after create"
    invite_token = m.group(0)
    async with pool.acquire() as conn:
        alice_id = str(await conn.fetchval(
            "SELECT id FROM users WHERE email='alice@x.test'"))

    async with client_factory() as c:
        # --- 2. Initial mode: the login page offers the token form.
        page = await c.get("/login")
        assert page.status_code == 200
        assert 'name="token"' in page.text and "Continue" in page.text

        # --- 3. Token login → 303 back to /login, pending cookie set.
        r = await _token_login(c, invite_token)
        assert r.status_code == 303, r.text
        assert r.headers["location"] == "/login"
        assert c.cookies.get(PENDING_COOKIE, "").startswith("pa_")
        # Server-side pending state, only the hash stored.
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "SELECT count(*) FROM pending_auth WHERE user_id=$1::uuid", alice_id)
        assert n == 1

        # No session was created by the token alone.
        assert COOKIE_NAME not in c.cookies

        # --- 4. GET /login now renders enroll mode (v1 copy, rebranded).
        page = await c.get("/login")
        assert "Register passkey now" in page.text
        assert "Register a passkey before your first sign-in" in page.text
        assert "it is never shown again" in page.text  # hidden reveal box markup

        # --- 5. Enroll begin: creation options + 'enroll' challenge + CSRF cookie.
        begin = await c.post("/auth/passkey/enroll/begin")
        assert begin.status_code == 200, begin.text
        body = begin.json()
        assert "challenge" in body and "rp" in body and "user" in body
        csrf = c.cookies.get(CSRF_COOKIE)
        assert csrf
        challenge = await _enroll_challenge(pool, alice_id)

        # --- 6. Enroll finish: passkey stored, token rotated, NO session.
        with patch("ocellio.web.onboarding.webauthn.verify_registration_response",
                   return_value=_fake_registration()):
            fin = await c.post("/auth/passkey/enroll/finish",
                               json=_enroll_finish_body(challenge),
                               headers={"X-CSRF-Token": csrf,
                                        "User-Agent": "OnboardTest/1.0"})
        assert fin.status_code == 200, fin.text
        data = fin.json()
        assert data["ok"] is True
        assert data["redirect"] == "/login"
        new_token = data["newToken"]
        assert new_token.startswith("pt_") and new_token != invite_token

        # No session minted on enrollment (v1: must re-login).
        assert "ocellio_session=st_" not in fin.headers.get("set-cookie", "")
        # Pending consumed server-side + cookie cleared.
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "SELECT count(*) FROM pending_auth WHERE user_id=$1::uuid", alice_id)
        assert n == 0
        assert not c.cookies.get(PENDING_COOKIE)

    # Passkey stored, bound to alice, device_name from the UA.
    async with pool.acquire() as conn:
        pk = await conn.fetchrow(
            "SELECT user_id::text AS uid, device_name FROM passkeys")
    assert pk is not None and pk["uid"] == alice_id
    assert pk["device_name"] == "OnboardTest/1.0"

    # Rotation: the invitation token is dead, the new one is live ('default', write).
    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(
            conn, hash_token(invite_token)) is None
        fresh = await find_active_personal_token_by_hash(conn, hash_token(new_token))
    assert fresh is not None
    assert fresh["scope_permission"] == "write"
    assert fresh["label"] == "default"

    # Audit trail: token-login + enrollment + rotation events were appended.
    async with pool.acquire() as conn:
        types = {r["event_type"] for r in await conn.fetch(
            "SELECT event_type FROM auth_events WHERE user_id=$1::uuid", alice_id)}
    assert {"login_success", "passkey_enrolled", "token_revoked",
            "token_issued"} <= types

    # The rotated-away token can no longer start a login.
    async with client_factory() as c:
        r = await _token_login(c, invite_token)
        assert r.status_code == 401
        assert "Sign-in failed." in r.text

    # --- 7. Second sign-in via passkey (existing usernameless login) works.
    from webauthn.authentication.verify_authentication_response import (
        VerifiedAuthentication,
    )
    verified = VerifiedAuthentication(
        credential_id=b"onboard-cred-bytes-1", new_sign_count=1,
        credential_backed_up=False, credential_device_type="single_device",
        user_verified=True)
    async with client_factory() as c:
        begin = await c.post("/auth/passkey/login/begin")
        assert begin.status_code == 200
        async with pool.acquire() as conn:
            login_challenge = await conn.fetchval(
                "SELECT challenge FROM webauthn_challenges WHERE purpose='login'")
        cid = _b64url(b"onboard-cred-bytes-1")
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            fin = await c.post("/auth/passkey/login/finish",
                               json={"id": cid, "rawId": cid, "type": "public-key",
                                     "response": {
                                         "clientDataJSON": _client_data_get(login_challenge),
                                         "authenticatorData": _b64url(b"\x00" * 37),
                                         "signature": _b64url(b"\x01" * 64)}})
        assert fin.status_code == 200, fin.text
        assert c.cookies.get(COOKIE_NAME, "").startswith("st_")

        # Full session works on a gated page…
        dash = await c.get("/pulse")
        assert dash.status_code == 200

        # --- 8. …and logout revokes it.
        c.cookies.set(CSRF_COOKIE, "lk")
        out = await c.post("/logout", data={"csrf_token": "lk"})
        assert out.status_code in (302, 303)
    async with pool.acquire() as conn:
        revoked = await conn.fetchval(
            "SELECT revoked_at FROM user_sessions WHERE user_id=$1::uuid", alice_id)
    assert revoked is not None


@pytest.mark.asyncio
async def test_admin_enrollment_rotation_keeps_admin_scope(pool, client_factory):
    """An ADMIN invitee's rotated token keeps permission='admin' — the
    rotation must never silently downgrade an admin to 'write'."""
    user, invite_token = await _seed_user_with_token(
        pool, name="Root Invitee", email="root@x.test", is_admin=True)
    async with client_factory() as c:
        r = await _token_login(c, invite_token)
        assert r.status_code == 303, r.text
        begin = await c.post("/auth/passkey/enroll/begin")
        assert begin.status_code == 200, begin.text
        csrf = c.cookies.get(CSRF_COOKIE)
        challenge = await _enroll_challenge(pool, user["id"])
        with patch("ocellio.web.onboarding.webauthn.verify_registration_response",
                   return_value=_fake_registration(b"admin-cred-bytes-1")):
            fin = await c.post("/auth/passkey/enroll/finish",
                               json=_enroll_finish_body(challenge,
                                                        b"admin-cred-bytes-1"),
                               headers={"X-CSRF-Token": csrf})
    assert fin.status_code == 200, fin.text
    new_token = fin.json()["newToken"]
    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(
            conn, hash_token(invite_token)) is None
        fresh = await find_active_personal_token_by_hash(conn, hash_token(new_token))
    assert fresh is not None
    assert fresh["scope_permission"] == "admin"
    assert fresh["label"] == "default"


# ===========================================================================
# Token login negatives
# ===========================================================================


@pytest.mark.asyncio
async def test_token_login_unknown_token_uniform_401(pool, client_factory):
    async with client_factory() as c:
        r = await _token_login(c, "pt_" + "A" * 32)
    assert r.status_code == 401
    assert "Sign-in failed." in r.text
    assert PENDING_COOKIE not in r.headers.get("set-cookie", "")


async def _seed_user_with_passkey(pool, *, name="Returning", email=None,
                                  cred=b"confirm-cred-1"):
    user, token = await _seed_user_with_token(pool, name=name, email=email)
    async with pool.acquire() as conn:
        await store_passkey(conn, user_id=user["id"], credential_id=_b64url(cred),
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])
    return user, token


@pytest.mark.asyncio
async def test_token_login_with_passkey_enters_passkey_confirm_mode(
        pool, client_factory):
    """v1 'passkey' mode: a token POST for a user WITH passkeys sets pending
    and /login re-renders as the confirm page (hint 'Angemeldet als …',
    auto-trigger button) — the token alone still never yields a session."""
    user, token = await _seed_user_with_passkey(pool)
    async with client_factory() as c:
        r = await _token_login(c, token)
        assert r.status_code == 303, r.text
        assert c.cookies.get(PENDING_COOKIE, "").startswith("pa_")
        assert COOKIE_NAME not in c.cookies  # no session from the token alone
        page = await c.get("/login")
        assert f"Signed in as {user['name']}" in page.text
        assert 'id="passkey-auth"' in page.text
        assert "Tap your passkey now to finish signing in." in page.text
        # v1 shows ONE thing per mode: no token form on the confirm page.
        assert 'name="token"' not in page.text


@pytest.mark.asyncio
async def test_passkey_confirm_completes_login_and_consumes_pending(
        pool, client_factory):
    """v1 auth/start + auth/finish: pending-bound challenge with
    allowCredentials for exactly the pending user; success issues a session
    and clears the pending state (v1 clearPendingAuth at finish)."""
    from webauthn.authentication.verify_authentication_response import (
        VerifiedAuthentication,
    )
    user, token = await _seed_user_with_passkey(pool)
    async with client_factory() as c:
        r = await _token_login(c, token)
        assert r.status_code == 303, r.text

        begin = await c.post("/auth/passkey/login/begin")
        assert begin.status_code == 200, begin.text
        allow = begin.json().get("allowCredentials") or []
        assert [a["id"] for a in allow] == [_b64url(b"confirm-cred-1")]
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT challenge, user_id::text AS uid FROM webauthn_challenges "
                "WHERE purpose='login'")
        assert row["uid"] == str(user["id"])  # challenge BOUND to the pending user

        verified = VerifiedAuthentication(
            credential_id=b"confirm-cred-1", new_sign_count=1,
            credential_backed_up=False, credential_device_type="single_device",
            user_verified=True)
        cid = _b64url(b"confirm-cred-1")
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            fin = await c.post("/auth/passkey/login/finish",
                               json={"id": cid, "rawId": cid, "type": "public-key",
                                     "response": {
                                         "clientDataJSON": _client_data_get(row["challenge"]),
                                         "authenticatorData": _b64url(b"\x00" * 37),
                                         "signature": _b64url(b"\x01" * 64)}})
        assert fin.status_code == 200, fin.text
        assert c.cookies.get(COOKIE_NAME, "").startswith("st_")
        assert not c.cookies.get(PENDING_COOKIE)
        async with pool.acquire() as conn:
            n = await conn.fetchval("SELECT count(*) FROM pending_auth")
        assert n == 0
        dash = await c.get("/pulse")
        assert dash.status_code == 200


@pytest.mark.asyncio
async def test_passkey_confirm_rejects_other_users_credential(
        pool, client_factory):
    """A pending-bound challenge must not accept a DIFFERENT user's credential
    (the confirm flow authenticates the pending user, nobody else)."""
    from webauthn.authentication.verify_authentication_response import (
        VerifiedAuthentication,
    )
    _, alice_token = await _seed_user_with_passkey(
        pool, name="Alice", cred=b"alice-cred-1")
    await _seed_user_with_passkey(
        pool, name="Mallory", email="m@x.test", cred=b"mallory-cred-1")

    async with client_factory() as c:
        r = await _token_login(c, alice_token)
        assert r.status_code == 303, r.text
        begin = await c.post("/auth/passkey/login/begin")
        assert begin.status_code == 200
        async with pool.acquire() as conn:
            challenge = await conn.fetchval(
                "SELECT challenge FROM webauthn_challenges WHERE purpose='login'")
        verified = VerifiedAuthentication(
            credential_id=b"mallory-cred-1", new_sign_count=1,
            credential_backed_up=False, credential_device_type="single_device",
            user_verified=True)
        cid = _b64url(b"mallory-cred-1")
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_authentication_response",
                   return_value=verified):
            fin = await c.post("/auth/passkey/login/finish",
                               json={"id": cid, "rawId": cid, "type": "public-key",
                                     "response": {
                                         "clientDataJSON": _client_data_get(challenge),
                                         "authenticatorData": _b64url(b"\x00" * 37),
                                         "signature": _b64url(b"\x01" * 64)}})
        assert fin.status_code == 400
        assert COOKIE_NAME not in c.cookies


@pytest.mark.asyncio
async def test_admin_env_token_in_login_form(pool, client_factory, monkeypatch):
    """v1: the admin token typed into the SAME form routes to /bootstrap while
    bootstrap is open; once closed it fails uniformly (no oracle)."""
    from ocellio.settings import settings as _settings
    admin_plain = "at_" + "Z" * 32
    monkeypatch.setattr(_settings, "admin_token_hash", hash_token(admin_plain))

    async with client_factory() as c:  # bootstrap open: no admin passkey yet
        r = await _token_login(c, admin_plain)
    assert r.status_code == 303
    assert r.headers["location"] == "/bootstrap"
    async with pool.acquire() as conn:  # no pending state for the env token
        assert await conn.fetchval("SELECT count(*) FROM pending_auth") == 0

    # Close bootstrap: an active admin user with a passkey exists, and (like
    # ensure_admin) a personal token whose hash IS the env admin token hash.
    async with pool.acquire() as conn:
        admin = await create_user(conn, name="Root", is_admin=True)
        await store_passkey(conn, user_id=admin["id"],
                            credential_id=_b64url(b"root-cred-1"),
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])
        await create_personal_token(
            conn, user_id=admin["id"], token_hash=hash_token(admin_plain),
            scope=Scope(permission="admin", contexts=None, kinds=None),
            label="bootstrap-admin")
    # The admin token now falls THROUGH to the personal-token path and enters
    # the v1 passkey-confirm mode — the bootstrapped admin's normal sign-in.
    # (The old 401 short-circuit locked the admin out; hit live 2026-06-11.)
    async with client_factory() as c:
        r = await _token_login(c, admin_plain)
        assert r.status_code == 303, r.text
        page = await c.get("/login")
        assert "Signed in as Root" in page.text
        assert 'id="passkey-auth"' in page.text


@pytest.mark.asyncio
async def test_token_login_inactive_user_uniform_401(pool, client_factory):
    user, token = await _seed_user_with_token(pool)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid",
                           user["id"])
    async with client_factory() as c:
        r = await _token_login(c, token)
    assert r.status_code == 401
    assert "Sign-in failed." in r.text


@pytest.mark.asyncio
async def test_token_login_empty_token_400(pool, client_factory):
    async with client_factory() as c:
        r = await _token_login(c, "   ")
    assert r.status_code == 400
    assert "Please enter a token." in r.text


@pytest.mark.asyncio
async def test_token_login_missing_csrf_403(pool, client_factory):
    """v1 re-renders the login page on CSRF failure ('Invalid CSRF token.
    Reload the page and try again.') with a FRESH csrf cookie, so a stale
    tab (the 10-min cookie expired) recovers with one resubmit — never a
    raw JSON error in the browser."""
    user, token = await _seed_user_with_token(pool)
    async with client_factory() as c:
        # No CSRF cookie and no form field (= expired-cookie case).
        r = await c.post("/login", data={"token": token})
    assert r.status_code == 403
    assert "Invalid CSRF token. Reload the page and try again." in r.text
    assert 'name="token"' in r.text                      # the login form again
    assert "ocellio_csrf=" in r.headers.get("set-cookie", "")  # fresh cookie


@pytest.mark.asyncio
async def test_token_login_rate_limited_429(pool, client_factory):
    """6th attempt from the same IP inside the window → 429 (limit is 5/10 min)."""
    async with client_factory() as c:
        for _ in range(5):
            r = await _token_login(c, "pt_" + "B" * 32)
            assert r.status_code == 401
        r = await _token_login(c, "pt_" + "B" * 32)
    assert r.status_code == 429
    assert "Too many attempts" in r.text
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT count(*) FROM auth_events WHERE event_type='rate_limit_hit'")
    assert n >= 1


# ===========================================================================
# Pending-auth negatives
# ===========================================================================


async def _login_to_pending(pool, client) -> tuple[dict, str]:
    """Seed a passkey-less user, token-login, return (user, pending_cookie)."""
    user, token = await _seed_user_with_token(pool)
    r = await _token_login(client, token)
    assert r.status_code == 303
    pending = client.cookies.get(PENDING_COOKIE)
    assert pending
    return user, pending


@pytest.mark.asyncio
async def test_repeat_token_login_replaces_pending(pool, client_factory):
    """A second token login REPLACES the pending row (one live pending per
    user, UNIQUE(user_id) upsert): no stale-row accumulation, and the
    superseded pa_ cookie is dead."""
    user, token = await _seed_user_with_token(pool)
    async with client_factory() as c:
        r1 = await _token_login(c, token)
        assert r1.status_code == 303
        first_pending = c.cookies.get(PENDING_COOKIE)
        assert first_pending
        r2 = await _token_login(c, token)
        assert r2.status_code == 303
        second_pending = c.cookies.get(PENDING_COOKIE)
        assert second_pending and second_pending != first_pending
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "SELECT count(*) FROM pending_auth WHERE user_id=$1::uuid",
                user["id"])
        assert n == 1
        # The superseded first cookie no longer opens the enrollment gate.
        c.cookies.set(PENDING_COOKIE, first_pending)
        begin = await c.post("/auth/passkey/enroll/begin")
    assert begin.status_code == 401


@pytest.mark.asyncio
async def test_expired_pending_falls_back_to_initial_mode(pool, client_factory):
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE pending_auth SET expires_at = now() - INTERVAL '1 second'")
        page = await c.get("/login")
        assert "Register passkey now" not in page.text
        assert 'name="token"' in page.text  # back to the token form
        begin = await c.post("/auth/passkey/enroll/begin")
    assert begin.status_code == 401
    assert begin.json()["detail"] == "no_pending_user"


@pytest.mark.asyncio
async def test_pending_cannot_reach_authenticated_pages(pool, client_factory):
    async with client_factory() as c:
        await _login_to_pending(pool, c)
        r = await c.get("/dashboard")
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_pending_user_deactivated_shows_error_and_clears(pool, client_factory):
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        async with pool.acquire() as conn:
            await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid",
                               user["id"])
        page = await c.get("/login")
        assert page.status_code == 200
        assert "no longer active" in page.text
        # State cleared server-side and the cookie dropped.
        async with pool.acquire() as conn:
            n = await conn.fetchval("SELECT count(*) FROM pending_auth")
        assert n == 0
        begin = await c.post("/auth/passkey/enroll/begin")
    assert begin.status_code == 401


@pytest.mark.asyncio
async def test_enroll_begin_requires_pending(pool, client_factory):
    async with client_factory() as c:
        r = await c.post("/auth/passkey/enroll/begin")
    assert r.status_code == 401
    assert r.json()["detail"] == "no_pending_user"


@pytest.mark.asyncio
async def test_enroll_begin_rejects_user_with_passkey(pool, client_factory):
    """Enrollment is for the FIRST passkey only (v1 enroll-mode gate)."""
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        async with pool.acquire() as conn:
            await store_passkey(conn, user_id=user["id"], credential_id="cred-y",
                                public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                                transports=["internal"])
        r = await c.post("/auth/passkey/enroll/begin")
    assert r.status_code == 400
    assert r.json()["detail"] == "already_enrolled"


@pytest.mark.asyncio
async def test_enroll_finish_requires_csrf(pool, client_factory):
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        begin = await c.post("/auth/passkey/enroll/begin")
        assert begin.status_code == 200
        challenge = await _enroll_challenge(pool, user["id"])
        # CSRF cookie is in the jar but the header is missing → 403.
        r = await c.post("/auth/passkey/enroll/finish",
                         json=_enroll_finish_body(challenge))
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_enroll_finish_pending_is_single_use(pool, client_factory):
    """A second finish (replay) fails: pending consumed, challenge consumed."""
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        begin = await c.post("/auth/passkey/enroll/begin")
        assert begin.status_code == 200
        csrf = c.cookies.get(CSRF_COOKIE)
        challenge = await _enroll_challenge(pool, user["id"])
        with patch("ocellio.web.onboarding.webauthn.verify_registration_response",
                   return_value=_fake_registration(b"single-use-cred")):
            ok = await c.post("/auth/passkey/enroll/finish",
                              json=_enroll_finish_body(challenge, b"single-use-cred"),
                              headers={"X-CSRF-Token": csrf})
            assert ok.status_code == 200
            # Replay the exact same request (cookie jar no longer has pending).
            c.cookies.set(PENDING_COOKIE, _pending)
            replay = await c.post("/auth/passkey/enroll/finish",
                                  json=_enroll_finish_body(challenge, b"single-use-cred"),
                                  headers={"X-CSRF-Token": csrf})
    assert replay.status_code in (400, 401)


@pytest.mark.asyncio
async def test_enroll_finish_failed_verify_keeps_pending_and_tokens(pool, client_factory):
    """Verification failure consumes only the challenge — the user can retry
    (pending intact) and the invitation token is NOT rotated (v1 behaviour)."""
    async with client_factory() as c:
        user, _pending = await _login_to_pending(pool, c)
        begin = await c.post("/auth/passkey/enroll/begin")
        assert begin.status_code == 200
        csrf = c.cookies.get(CSRF_COOKIE)
        challenge = await _enroll_challenge(pool, user["id"])
        with patch("ocellio.web.onboarding.webauthn.verify_registration_response",
                   side_effect=Exception("bad attestation")):
            r = await c.post("/auth/passkey/enroll/finish",
                             json=_enroll_finish_body(challenge),
                             headers={"X-CSRF-Token": csrf})
    assert r.status_code == 400
    assert r.json()["detail"] == "enrollment_failed"
    async with pool.acquire() as conn:
        n_pending = await conn.fetchval("SELECT count(*) FROM pending_auth")
        n_active = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE revoked_at IS NULL")
        n_passkeys = await conn.fetchval("SELECT count(*) FROM passkeys")
    assert n_pending == 1
    assert n_active == 1
    assert n_passkeys == 0
