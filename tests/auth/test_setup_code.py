"""Self-hosting: the first admin via a setup code in the log (task 06b09312-1057).

owner 2026-11-28: "setup code in the log". Without OCELLIO_ADMIN_TOKEN_HASH and
without users the app creates a one-time code at startup. It opens
/bootstrap/session only, is re-keyed on every start while setup is open,
and dies with the first passkey.
"""
from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from httpx import ASGITransport

from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.setup_code import SETUP_LABEL, ensure_setup_code
from ocellio.auth.tokens import hash_token
from ocellio.settings import settings

from .test_webauthn_routes import (
    _FAKE_PUBLIC_KEY, TestRegistrationFinish, _make_verified_registration, _post,
)
from .test_webauthn_routes import _make_app as _webauthn_app


@pytest.fixture(autouse=True)
def _no_env_token(monkeypatch):
    monkeypatch.setattr(settings, "admin_token_hash", "")


async def _rows(pool):
    async with pool.acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT token_hash, revoked_at, expires_at - now() AS ttl FROM personal_tokens "
            "WHERE label = $1", SETUP_LABEL)]


@pytest.mark.asyncio
async def test_fresh_instance_gets_a_code_that_only_opens_bootstrap(pool):
    code = await ensure_setup_code(pool)
    assert code and code.startswith("pt_")
    rows = await _rows(pool)
    assert len(rows) == 1 and rows[0]["token_hash"] == hash_token(code)
    assert 23 * 3600 < rows[0]["ttl"].total_seconds() <= 24 * 3600
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM users WHERE is_admin") == 1
        assert await resolve_scope_from_token(conn, code) is None          # no bearer
        boot = await resolve_scope_from_token(conn, code, allow_env_admin=True)
    assert boot is not None and boot.scope.is_admin()


@pytest.mark.asyncio
async def test_a_restart_re_keys_the_code(pool):
    first = await ensure_setup_code(pool)
    second = await ensure_setup_code(pool)
    assert second and second != first
    rows = await _rows(pool)
    assert [r["token_hash"] for r in rows] == [hash_token(second)]


@pytest.mark.asyncio
async def test_no_code_with_an_env_token(pool, monkeypatch):
    monkeypatch.setattr(settings, "admin_token_hash", "a" * 64)
    assert await ensure_setup_code(pool) is None
    assert await _rows(pool) == []


@pytest.mark.asyncio
async def test_bootstrap_session_accepts_the_code(pool):
    from ocellio.api import create_app
    from ocellio.embed.client import StubEmbedder
    code = await ensure_setup_code(pool)
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="https://testserver") as c:
        r = await c.post("/bootstrap/session", headers={"Authorization": f"Bearer {code}"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert "ocellio_session" in r.cookies


@pytest.mark.asyncio
async def test_the_first_passkey_revokes_the_code_and_closes_setup(pool):
    code = await ensure_setup_code(pool)
    async with pool.acquire() as conn:
        admin_id = await conn.fetchval("SELECT id FROM users WHERE is_admin LIMIT 1")
    from .test_webauthn_routes import _inject_session
    session = await _inject_session(pool, str(admin_id))
    helper = TestRegistrationFinish()
    challenge, csrf = await helper._do_begin_and_get_challenge(pool, {"id": admin_id}, session)
    verified = _make_verified_registration(cred_id=b"setup-code-first-passkey",
                                           public_key=_FAKE_PUBLIC_KEY)
    with patch("ocellio.auth.webauthn_routes.webauthn.verify_registration_response",
               return_value=verified):
        resp = await _post(_webauthn_app(pool), "/auth/passkey/register/finish",
                           cookies={"ocellio_session": session, "ocellio_csrf": csrf},
                           headers={"X-CSRF-Token": csrf},
                           json=helper._finish_payload(challenge))
    assert resp.status_code == 200, resp.text
    assert (await _rows(pool))[0]["revoked_at"] is not None
    async with pool.acquire() as conn:
        assert await resolve_scope_from_token(conn, code, allow_env_admin=True) is None
    assert await ensure_setup_code(pool) is None        # setup closed: no new code
