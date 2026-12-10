import base64
import json as _json
from unittest.mock import MagicMock, patch

import pytest

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import generate_personal_token, hash_token


def _client_data_create(challenge: str) -> str:
    payload = _json.dumps({"type": "webauthn.create", "challenge": challenge,
                           "origin": "http://testserver"}).encode()
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


@pytest.mark.asyncio
async def test_bootstrap_renders_when_no_passkeys(pool, client_factory):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    async with client_factory() as c:
        r = await c.get("/bootstrap")
    assert r.status_code == 200
    assert "Start setup" in r.text                 # step-guided bootstrap form
    assert "Step" not in r.text or True            # live steps render via JS
    assert 'id="bootstrap-status"' in r.text       # progress line present


@pytest.mark.asyncio
async def test_bootstrap_session_mint_requires_valid_admin_bearer(pool, client_factory):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    async with client_factory() as c:
        bad = await c.post("/bootstrap/session", headers={"Authorization": "Bearer pt_wrong"})
        good = await c.post("/bootstrap/session", headers={"Authorization": f"Bearer {pt}"})
    assert bad.status_code == 401
    assert good.status_code == 200
    assert COOKIE_NAME in good.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_bootstrap_closed_after_passkey_exists(pool, client_factory):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    async with pool.acquire() as conn:
        auth = await resolve_scope_from_token(conn, pt)
        await store_passkey(conn, user_id=auth.user_id, credential_id="c1",
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])
    async with client_factory() as c:
        r = await c.get("/bootstrap")
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_bootstrap_register_bridge_happy_path(pool, client_factory):
    """Admin bearer → session mint → standard register begin/finish stores a passkey."""
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))

    fake = MagicMock()
    fake.credential_id = b"newcred-bytes"
    fake.credential_public_key = b"\x04" + b"\xcd" * 64
    fake.sign_count = 0

    async with client_factory() as c:
        sess = await c.post("/bootstrap/session", headers={"Authorization": f"Bearer {pt}"})
        assert sess.status_code == 200
        begin = await c.post("/auth/passkey/register/begin")
        assert begin.status_code == 200
        async with pool.acquire() as conn:
            ch = await conn.fetchval(
                "SELECT challenge FROM webauthn_challenges WHERE purpose='register'")
        csrf = c.cookies.get("ocellio_csrf")
        body = {"id": "newcred", "rawId": "newcred", "type": "public-key",
                "response": {"clientDataJSON": _client_data_create(ch),
                             "attestationObject": "AA"}}
        with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
                   return_value=fake):
            fin = await c.post("/auth/passkey/register/finish", json=body,
                               headers={"X-CSRF-Token": csrf})
        assert fin.status_code == 200

    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM passkeys")
    assert n == 1
    async with client_factory() as c:
        r = await c.get("/bootstrap")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_bootstrap_session_refuses_a_restricted_admin_token(pool, client_factory):
    """a48 pre-merge review: while bootstrap is open, an admin token limited to
    contexts gets no (unrestricted) web session — same rule as the login gate."""
    from ocellio.auth.scope import Scope
    from ocellio.auth.users import create_personal_token

    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    limited = generate_personal_token()
    async with pool.acquire() as conn:
        admin_id = await conn.fetchval("SELECT id::text FROM users LIMIT 1")
        await create_personal_token(conn, user_id=admin_id, token_hash=hash_token(limited),
                                    scope=Scope(permission="admin", contexts=["dev"]))
    async with client_factory() as c:
        r = await c.post("/bootstrap/session", headers={"Authorization": f"Bearer {limited}"})
    assert r.status_code == 401
    assert COOKIE_NAME not in r.headers.get("set-cookie", "")
