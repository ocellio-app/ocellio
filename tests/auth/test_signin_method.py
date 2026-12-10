"""Sign-in method on the token path (task 06b18320, decision "passt. go" 2B):
an account set to "Passkey only" cannot start a web sign-in with a token,
emergency sign-in tokens included; the env admin token stays the emergency key.
The helpers derive the method in force."""
from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport

from ocellio.auth.bootstrap import ensure_admin, sync_admin_login_token
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.scope import Scope
from ocellio.auth.signin_method import effective_method, set_method
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.settings import settings

from .test_onboarding import _token_login

PENDING_COOKIE = "ocellio_pending"


@pytest.fixture
async def web_app(pool):
    from ocellio.api import create_app
    from ocellio.embed.client import StubEmbedder
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    return app


def _client(web_app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=web_app),
                             base_url="https://testserver", follow_redirects=False)


async def _person(pool, *, passkeys: int, method: str | None) -> tuple[str, str]:
    token = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Pat", is_admin=False, email="pat@x.test")
        uid = str(user["id"])
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(token),
                                    scope=Scope(permission="write"), label="sign-in")
        for i in range(passkeys):
            await store_passkey(conn, user_id=uid, credential_id=f"cred-{i}",
                                public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                                transports=["internal"])
        if method:
            await set_method(conn, uid, method)
    return uid, token


@pytest.mark.asyncio
async def test_passkey_only_refuses_the_token_path(pool, web_app):
    uid, token = await _person(pool, passkeys=1, method="passkey_only")
    async with _client(web_app) as c:
        r = await _token_login(c, token)
        assert r.status_code == 401
        assert "This account signs in with a passkey only." in r.text
        assert PENDING_COOKIE not in c.cookies
    async with pool.acquire() as conn:
        detail = await conn.fetchval(
            "SELECT detail FROM auth_events WHERE event_type = 'login_failure' "
            "AND user_id = $1::uuid", uid)
    assert json.loads(detail) == {"method": "token", "reason": "passkey_only"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [None, "passkey_first", "passkey_or_token"])
async def test_other_methods_keep_the_token_path(pool, web_app, method):
    _, token = await _person(pool, passkeys=1, method=method)
    async with _client(web_app) as c:
        r = await _token_login(c, token)
        assert r.status_code == 303 and PENDING_COOKIE in c.cookies


@pytest.mark.asyncio
async def test_env_admin_token_stays_the_emergency_key(pool, web_app, monkeypatch):
    """An admin on "Passkey only" can still start with a freshly rotated env token."""
    old = generate_personal_token()
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(old))
    await ensure_admin(pool, hash_token(old))
    async with pool.acquire() as conn:
        uid = str(await conn.fetchval("SELECT id FROM users WHERE is_admin LIMIT 1"))
        await store_passkey(conn, user_id=uid, credential_id="Y3JlZC1zaWduaW4",
                            public_key=b"pk", sign_count=0, transports=["internal"])
        await set_method(conn, uid, "passkey_only")
    new = generate_personal_token()
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(new))
    assert await sync_admin_login_token(pool, hash_token(new)) == "rotated"
    async with _client(web_app) as c:
        r = await _token_login(c, new)
        assert r.status_code == 303 and PENDING_COOKIE in c.cookies


@pytest.mark.asyncio
async def test_effective_method(pool):
    uid, _ = await _person(pool, passkeys=0, method=None)
    async with pool.acquire() as conn:
        assert await effective_method(conn, uid) == "passkey_or_token"   # no passkey yet
        await store_passkey(conn, user_id=uid, credential_id="cred-x",
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])
        assert await effective_method(conn, uid) == "passkey_first"      # the default
        await set_method(conn, uid, "passkey_or_token")
        assert await effective_method(conn, uid) == "passkey_or_token"
        with pytest.raises(ValueError):
            await set_method(conn, uid, "password")
