"""a48, task 06abd441: a restricted pt_ token never opens the web.

The web session is unrestricted by design (web/deps.load_auth_context: no
context/kind limit, write or admin). A token with a context or kind limit, or
with read permission, would leave its scope the moment it reached that
session — via the first-passkey enrollment (which also rotated it to an
unrestricted write token) or via the passkey confirm. So /login stops such a
token before pending-auth and logs a login_failure; unrestricted tokens keep
the existing flow (tests/auth/test_onboarding.py).
"""
from __future__ import annotations

import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from ocellio.api import create_app
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.embed.client import StubEmbedder

BASE_URL = "https://testserver"
PENDING_COOKIE = "ocellio_pending"


@pytest_asyncio.fixture
async def web_app(pool):
    app = create_app()  # no lifespan; inject state (S2-D pattern)
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    return app


@pytest.fixture
def client_factory(web_app):
    def _make():
        return httpx.AsyncClient(transport=ASGITransport(app=web_app),
                                 base_url=BASE_URL, follow_redirects=False)
    return _make


async def _seed(pool, scope: Scope, *, email: str) -> tuple[dict, str]:
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Bot", is_admin=False, email=email)
        await create_personal_token(conn, user_id=user["id"],
                                    token_hash=hash_token(plaintext),
                                    scope=scope, label="bot")
    return user, plaintext


async def _token_login(client, token: str):
    page = await client.get("/login")
    assert page.status_code == 200
    csrf = client.cookies.get(CSRF_COOKIE)
    assert csrf
    return await client.post("/login", data={"csrf_token": csrf, "token": token,
                                             "next": "/"})


async def _failures(pool, user_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT outcome, source, detail FROM auth_events "
            "WHERE event_type = 'login_failure' AND user_id = $1::uuid", user_id)
    return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]


RESTRICTED = [
    Scope(permission="write", contexts=["dev"], kinds=None),
    Scope(permission="write", contexts=None, kinds=["task"]),
    Scope(permission="read", contexts=None, kinds=None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", RESTRICTED, ids=["contexts", "kinds", "read"])
async def test_restricted_token_cannot_start_web_login(pool, client_factory, scope):
    """No pending-auth (so no enrollment and no passkey confirm), the uniform
    401 and a login_failure with the reason for the audit log."""
    user, token = await _seed(pool, scope, email=f"bot-{scope.permission}"
                              f"-{bool(scope.contexts)}-{bool(scope.kinds)}@x.test")
    async with client_factory() as c:
        r = await _token_login(c, token)
    assert r.status_code == 401
    assert "Sign-in failed." in r.text
    assert PENDING_COOKIE not in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        pending = await conn.fetchval(
            "SELECT count(*) FROM pending_auth WHERE user_id = $1::uuid", user["id"])
    assert pending == 0
    failures = await _failures(pool, user["id"])
    assert len(failures) == 1
    assert failures[0]["outcome"] == "failure"
    assert failures[0]["source"] == "web"
    assert failures[0]["detail"] == {"method": "token", "reason": "restricted_token"}


@pytest.mark.asyncio
async def test_restricted_token_cannot_reach_passkey_confirm(pool, client_factory):
    """A user who already has a passkey gets no confirm step either — the gate
    sits before pending-auth, not only before the enrollment."""
    user, token = await _seed(pool, Scope(permission="write", contexts=["dev"]),
                              email="bot-with-passkey@x.test")
    async with pool.acquire() as conn:
        await store_passkey(conn, user_id=user["id"], credential_id="cmVzdHJpY3RlZA",
                            public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                            transports=["internal"])
    async with client_factory() as c:
        r = await _token_login(c, token)
    assert r.status_code == 401
    assert PENDING_COOKIE not in r.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_unrestricted_token_still_reaches_pending(pool, client_factory):
    """Control: the gate does not touch the normal human login."""
    user, token = await _seed(pool, Scope(permission="write"),
                              email="human@x.test")
    async with client_factory() as c:
        r = await _token_login(c, token)
        assert r.status_code == 303, r.text
        assert c.cookies.get(PENDING_COOKIE)
    assert await _failures(pool, user["id"]) == []
