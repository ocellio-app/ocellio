"""The env admin token is only the emergency key (task 06ad32b8-f988).

owner 2026-11-27: "emergency key only"; 2026-11-28: "passkey button on the login page".
- OCELLIO_ADMIN_TOKEN never resolves as a bearer (/mcp, API); only
  /bootstrap/session accepts it, while the setup is open.
- Once the admin has a passkey, the login page signs in with the passkey
  alone, and the env token starts a sign-in only once after each rotation.
"""
from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport

from ocellio.auth.bootstrap import ensure_admin, sync_admin_login_token
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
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


async def _admin(pool, monkeypatch, *, passkey: bool) -> tuple[str, str]:
    """The bootstrap admin with env token `env`; returns (user_id, env)."""
    env = generate_personal_token()
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(env))
    await ensure_admin(pool, hash_token(env))
    async with pool.acquire() as conn:
        uid = str(await conn.fetchval("SELECT id FROM users WHERE is_admin LIMIT 1"))
        if passkey:
            await store_passkey(conn, user_id=uid, credential_id="Y3JlZC1icmVhay1nbGFzcw",
                                public_key=b"pk", sign_count=0, transports=["internal"])
    return uid, env


@pytest.mark.asyncio
async def test_env_token_is_no_bearer_but_another_admin_token_is(pool, monkeypatch):
    uid, env = await _admin(pool, monkeypatch, passkey=True)
    own = generate_personal_token()
    async with pool.acquire() as conn:
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(own),
                                    scope=Scope(permission="admin"), label="cli")
        assert await resolve_scope_from_token(conn, env) is None
        assert (await resolve_scope_from_token(conn, own)).scope.is_admin()
        # The refused lookup did not touch the row (no last_used_at).
        assert await conn.fetchval(
            "SELECT last_used_at FROM personal_tokens WHERE token_hash = $1",
            hash_token(env)) is None
        # Only bootstrap asks for it explicitly.
        boot = await resolve_scope_from_token(conn, env, allow_env_admin=True)
        assert boot is not None and boot.user_id == uid


@pytest.mark.asyncio
async def test_login_page_offers_the_passkey_first(pool, web_app):
    async with _client(web_app) as c:
        page = await c.get("/login")
    html = page.text
    assert '<button id="login-btn" type="button">Sign in with passkey</button>' in html
    assert html.index('id="login-btn"') < html.index('class="token-login"')


async def _login_failures(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT detail FROM auth_events "
                                "WHERE event_type = 'login_failure' ORDER BY seq")
    return [json.loads(r["detail"]) for r in rows]


@pytest.mark.asyncio
async def test_with_a_passkey_the_env_token_is_refused_at_login(pool, web_app, monkeypatch):
    _, env = await _admin(pool, monkeypatch, passkey=True)
    async with pool.acquire() as conn:   # the admin used it before (prod today)
        await conn.execute("UPDATE personal_tokens SET last_used_at = now() "
                           "WHERE token_hash = $1", hash_token(env))
    async with _client(web_app) as c:
        r = await _token_login(c, env)
        assert PENDING_COOKIE not in c.cookies
    assert r.status_code == 401
    assert "only the emergency key" in r.text
    assert {"method": "token", "reason": "admin_token_emergency_only"} in await _login_failures(pool)


@pytest.mark.asyncio
async def test_after_a_rotation_the_env_token_signs_in_once(pool, web_app, monkeypatch):
    _, old = await _admin(pool, monkeypatch, passkey=True)
    new = generate_personal_token()
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(new))
    assert await sync_admin_login_token(pool, hash_token(new)) == "rotated"
    async with _client(web_app) as c:
        first = await _token_login(c, new)
        assert first.status_code == 303 and PENDING_COOKIE in c.cookies
    async with _client(web_app) as c:
        second = await _token_login(c, new)
    assert second.status_code == 401 and "only the emergency key" in second.text
    async with _client(web_app) as c:
        assert (await _token_login(c, old)).status_code == 401   # old value is dead


@pytest.mark.asyncio
async def test_without_a_passkey_the_env_token_still_leads_to_bootstrap(
        pool, web_app, monkeypatch):
    _, env = await _admin(pool, monkeypatch, passkey=False)
    async with _client(web_app) as c:
        r = await _token_login(c, env)
    assert r.status_code == 303 and r.headers["location"] == "/bootstrap"
