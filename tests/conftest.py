import os
import secrets

import pytest
import pytest_asyncio
from testcontainers.postgres import PostgresContainer
from ocellio.db.pool import make_pool
from ocellio.db.migrate import migrate

# Docker Desktop on macOS puts the socket at ~/.docker/run/docker.sock rather
# than the traditional /var/run/docker.sock.  Set DOCKER_HOST automatically so
# testcontainers finds the daemon without requiring an external env variable.
_docker_desktop_sock = os.path.expanduser("~/.docker/run/docker.sock")
if "DOCKER_HOST" not in os.environ and os.path.exists(_docker_desktop_sock):
    os.environ["DOCKER_HOST"] = f"unix://{_docker_desktop_sock}"


_TEMPLATE_DB = "ocellio_tmpl"


def _with_db(dsn: str, dbname: str) -> str:
    """Same server and credentials, another database."""
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path="/" + dbname))


async def _build_template(dsn: str) -> None:
    """Migrate ONCE into a template database (2026-11-20, owner: option 1).
    Every test then gets a fresh copy instead of dropping the schema and
    re-running all migrations (~0.7 s per test on the Pi)."""
    import asyncpg
    admin = await asyncpg.connect(_with_db(dsn, "postgres"))
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {_TEMPLATE_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {_TEMPLATE_DB}")
    finally:
        await admin.close()
    p = await make_pool(_with_db(dsn, _TEMPLATE_DB))
    try:
        await migrate(p)
    finally:
        await p.close()


@pytest.fixture(scope="session")
def pg_dsn():
    # pgvector image so CREATE EXTENSION vector works.
    # driver=None yields a plain postgresql:// URL that asyncpg accepts directly.
    import asyncio
    with PostgresContainer(
        image="pgvector/pgvector:pg16",
        username="ocellio", password="ocellio", dbname="ocellio",
        driver=None,
    ) as pg:
        url = pg.get_connection_url()
        asyncio.run(_build_template(url))
        yield url


@pytest_asyncio.fixture
async def pool(pg_dsn):
    """Clean slate per test: the test database is a fresh copy of the
    migrated template — same state as drop schema + migrate, much faster."""
    import asyncpg
    admin = await asyncpg.connect(_with_db(pg_dsn, "postgres"))
    try:
        await admin.execute("DROP DATABASE IF EXISTS ocellio WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE ocellio TEMPLATE {_TEMPLATE_DB}")
    finally:
        await admin.close()
    p = await make_pool(pg_dsn)
    yield p
    await p.close()


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _reset_oauth_rate_limiters():
    """The wave-1 OAuth limiters are module-global (in-process by design);
    clear their windows between tests so suites that hammer /oauth/* stay
    deterministic — same pattern as the share limiter reset."""
    from ocellio.auth import oauth_routes
    limiters = (oauth_routes._REGISTER_LIMIT, oauth_routes._TOKEN_LIMIT,
                oauth_routes._AUTHORIZE_LIMIT)
    for limiter in limiters:
        limiter._hits.clear()
    yield
    for limiter in limiters:
        limiter._hits.clear()


@_pytest.fixture(autouse=True)
def _reset_a48_rate_limiters():
    """a48: the /mcp and /api/search limiters and their report throttles are
    module-global too — clear them so no test inherits another's budget."""
    from ocellio.mcp import guard
    from ocellio.web import admin_ops
    from ocellio.web import api as web_api

    def _clear():
        for limiter in (guard._MCP_LIMIT, web_api._SEARCH_LIMIT,
                        admin_ops._ADMIN_DENY_LIMIT):
            limiter._hits.clear()
        for throttle in (guard._MCP_REPORT, web_api._SEARCH_REPORT,
                         admin_ops._ADMIN_DENY_REPORT, guard._KNOWN_BEARERS):
            throttle._until.clear()

    _clear()
    yield
    _clear()


@pytest.fixture
def seed_legacy_github_source(pool, monkeypatch):
    """Creates a github row of the OLD kind directly in webhook_sources. Since the
    GitHub app (spec 2026-09-09) ws.create_source(type="github") is blocked;
    such rows now arise only here — so that the revoke from migration 0025
    stays testable (tests/test_github_app_phase2_migration.py) and so that it is proven
    that /webhooks no longer shows them at all (tests/web/test_webhooks_admin.py).
    Returns (source_id, secret). Sets a Fernet key if the test has none."""
    from cryptography.fernet import Fernet
    from ocellio import crypto
    from ocellio.settings import settings

    async def _seed(*, slug: str = "legacy", name: str | None = None,
                    permission: str = "write", contexts: list[str] | None = None,
                    kinds: list[str] | None = None, target_context: str = "dev",
                    project_id: str | None = None) -> tuple[str, str]:
        if not settings.webhook_enc_key:
            monkeypatch.setattr(settings, "webhook_enc_key",
                                Fernet.generate_key().decode())
        secret = secrets.token_urlsafe(32)
        async with pool.acquire() as conn:
            sid = await conn.fetchval(
                """INSERT INTO webhook_sources
                     (name, slug, type, secret_enc, scope_permission, scope_contexts,
                      scope_kinds, target_context, created_by, project_id)
                   VALUES ($1,$2,'github',$3,$4,$5,$6,$7,NULL,$8::uuid)
                   RETURNING id""",
                name or slug, slug, crypto.encrypt(secret), permission, contexts,
                kinds, target_context, project_id)
        return str(sid), secret
    return _seed
