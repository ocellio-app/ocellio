"""a50 — incident 2026-10-14 replayed through the REAL production lifespan.

The admin rotated OCELLIO_ADMIN_TOKEN (new hash in Coolify) and revoked the
``bootstrap-admin`` token that still held the leaked value: the web sign-in
(token → passkey) then had no valid token left. With a50 the next start re-keys
that token to the new env hash: the new value signs in, the old one is dead.
"""
from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport

from ocellio import api
from ocellio.auth.bootstrap import ADMIN_LOGIN_LABEL
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.tokens import hash_token
from ocellio.embed.client import StubEmbedder
from ocellio.settings import settings

OLD_PLAIN = "pt_" + "o" * 32
NEW_PLAIN = "pt_" + "n" * 32


@pytest.fixture
def prod_settings(pg_dsn, monkeypatch):
    """Point the production lifespan at the test database, without sidecar."""
    monkeypatch.setattr(settings, "database_url", pg_dsn)
    monkeypatch.setattr(settings, "stub_sidecar", True)
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(OLD_PLAIN))


@pytest.fixture(autouse=True)
def _reset_login_limit():
    from ocellio.web.onboarding import _LOGIN_LIMIT
    _LOGIN_LIMIT._hits.clear()
    yield
    _LOGIN_LIMIT._hits.clear()


async def _start_and_stop() -> None:
    async with api._lifespan(api.create_app()):
        pass


async def _token_login(pool, token: str) -> httpx.Response:
    app = api.create_app()  # no lifespan; inject state (S2-D pattern)
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="https://testserver",
                                 follow_redirects=False) as c:
        assert (await c.get("/login")).status_code == 200
        return await c.post("/login", data={"csrf_token": c.cookies.get(CSRF_COOKIE),
                                            "token": token, "next": "/"})


async def test_rotated_env_token_signs_in_after_restart(pool, prod_settings, monkeypatch):
    await _start_and_stop()  # first start: ensure_admin seeds admin + bootstrap-admin
    async with pool.acquire() as conn:
        admin_id = await conn.fetchval("SELECT id FROM users WHERE is_admin")
        await store_passkey(conn, user_id=str(admin_id), credential_id="cred-root",
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])  # bootstrap closed
        # The incident: the row holding the leaked value gets revoked …
        await conn.execute(
            "UPDATE personal_tokens SET revoked_at = now() WHERE label = $1",
            ADMIN_LOGIN_LABEL)
    # … and the env admin token is rotated (new hash in Coolify, redeploy).
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(NEW_PLAIN))

    await _start_and_stop()

    ok = await _token_login(pool, NEW_PLAIN)
    assert ok.status_code == 303 and ok.headers["location"] == "/login"
    assert "ocellio_pending" in ok.headers.get("set-cookie", "")  # → passkey confirm
    assert (await _token_login(pool, OLD_PLAIN)).status_code == 401

    await _start_and_stop()  # an unchanged env changes nothing
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM auth_events WHERE event_type = 'token_rotated'") == 1
