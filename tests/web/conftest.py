"""Shared fixtures for the S4 web-shell tests.

Helpers are exposed as fixtures (callables bound to the `pool` fixture) rather
than importable module functions: the test package layout (no tests/__init__.py,
default prepend import mode) makes `from tests.web.conftest import ...` fragile,
so fixture injection is the robust, canonical pytest pattern here.
"""
from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from uuid_extensions import uuid7

from ocellio.api import create_app
from ocellio.auth.passkeys import store_passkey
from ocellio.auth.sessions import create_session
from ocellio.auth.users import create_user
from ocellio.embed.client import StubEmbedder

# https so the session/CSRF cookies (Secure=True) round-trip through the httpx
# cookie jar like a real browser — flows that rely on Set-Cookie (bootstrap
# session mint → register) need this; explicit-cookie tests work either way.
BASE_URL = "https://testserver"


@pytest_asyncio.fixture
async def web_app(pool):
    app = create_app()  # no lifespan; inject state (S2-D pattern)
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    return app


@pytest.fixture
def client_factory(web_app, request):
    german = request.node.get_closest_marker("german_ui") is not None

    def _make(cookies=None, *, peer=None):
        """peer: the socket peer's IP (default 127.0.0.1). CF-Connecting-IP
        only counts from a Cloudflare edge (ocellio.client_ip)."""
        jar = dict(cookies or {})
        if german:
            jar.setdefault("ocellio_lang", "de")
        transport = (ASGITransport(app=web_app, client=(peer, 443)) if peer
                     else ASGITransport(app=web_app))
        return httpx.AsyncClient(
            transport=transport, base_url=BASE_URL, cookies=jar, follow_redirects=False)
    return _make


@pytest.fixture(autouse=True)
def _german_ui_marker(request):
    """Tests marked ``german_ui`` pin German texts (task 06b09311): German for
    in-process calls here, and client_factory adds the language cookie for
    requests. Unmarked tests run in the English default."""
    if request.node.get_closest_marker("german_ui") is None:
        yield
        return
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


@pytest.fixture(autouse=True)
def _reset_share_rate_limiter():
    """Clear the in-process share rate limiter between tests (deterministic 429 tests)."""
    from ocellio.web import shares
    shares._RATE.clear()
    yield
    shares._RATE.clear()


@pytest.fixture
def seed_user(pool):
    async def _seed(*, is_admin: bool = False, email: str | None = None) -> str:
        async with pool.acquire() as conn:
            u = await create_user(conn, name="Human", is_admin=is_admin,
                                  email=email or f"u{uuid.uuid4().hex}@x.test")
        return u["id"]
    return _seed


@pytest.fixture
def mint_session(pool):
    async def _mint(user_id: str) -> str:
        async with pool.acquire() as conn:
            return await create_session(conn, user_id)
    return _mint


@pytest.fixture
def seed_node(pool):
    async def _seed(*, kind="concept", title="Postgres pgvector tuning",
                    body="hybrid search notes", context="dev",
                    status="active", node_id=None) -> str:
        nid = node_id or str(uuid7())
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO nodes (id, kind, title, body, properties, context,
                                      status, last_event_seq)
                   VALUES ($1::uuid,$2,$3,$4,'{}'::jsonb,$5,$6,0)""",
                nid, kind, title, body, context, status)
        return nid
    return _seed


@pytest.fixture
def seed_edge(pool):
    async def _seed(src, dst, label="relates_to", context="dev") -> str:
        eid = str(uuid7())
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO edges (id, src_id, dst_id, label, properties, context,
                                      source, last_event_seq)
                   VALUES ($1::uuid,$2::uuid,$3::uuid,$4,'{}'::jsonb,$5,'test',0)""",
                eid, src, dst, label, context)
        return eid
    return _seed


@pytest.fixture
def seed_event(pool):
    """Insert a raw graph event (dashboard activity feed / 30d score tests)."""
    async def _seed(target_id, *, event_type="node_created", target="node",
                    actor="system", context="dev", created_at=None,
                    source="test") -> str:
        eid = str(uuid7())
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO events (id, event_type, target, target_id, payload,
                                       context, actor, source, created_at)
                   VALUES ($1::uuid,$2,$3,$4::uuid,'{}'::jsonb,$5,$6,$7,
                           coalesce($8, now()))""",
                eid, event_type, target, target_id, context, actor, source,
                created_at)
        return eid
    return _seed


@pytest.fixture
def enroll_passkey(pool):
    async def _enroll(user_id: str, credential_id: str = "cred-1"):
        async with pool.acquire() as conn:
            await store_passkey(conn, user_id=user_id, credential_id=credential_id,
                                public_key=b"\x04" + b"\xab" * 64, sign_count=0,
                                transports=["internal"])
    return _enroll
