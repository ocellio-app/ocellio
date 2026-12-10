"""F040 — the scope backfill runs on every app start, right after migrate().

These tests drive the REAL production lifespan (api._lifespan) against the
testcontainer database: pool, migrate, backfill, embedder, MCP mount.
"""
from __future__ import annotations

import uuid

import pytest

from ocellio import api
from ocellio.auth.users import create_user
from ocellio.canon.registry import register_value
from ocellio.ops import canonicalize_scopes
from ocellio.settings import settings


@pytest.fixture
def prod_settings(pg_dsn, monkeypatch):
    """Point the production lifespan at the test database, without sidecar
    and without admin bootstrap."""
    monkeypatch.setattr(settings, "database_url", pg_dsn)
    monkeypatch.setattr(settings, "stub_sidecar", True)
    monkeypatch.setattr(settings, "admin_token_hash", "")


async def _start_and_stop() -> None:
    async with api._lifespan(api.create_app()):
        pass


async def _events(pool) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM auth_events WHERE event_type = $1",
            canonicalize_scopes.EVENT_TYPE)


async def test_start_canonicalizes_scopes_and_second_start_changes_nothing(
        pool, prod_settings):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        uid = (await create_user(conn, name="Owner", is_admin=False))["id"]
        pt = await conn.fetchval(
            "INSERT INTO personal_tokens (user_id, token_hash, scope_permission, "
            "scope_contexts) VALUES ($1::uuid, $2, 'write', ARRAY['ACME Labs']) "
            "RETURNING id", uid, uuid.uuid4().hex)

    await _start_and_stop()

    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT scope_contexts FROM personal_tokens WHERE id = $1", pt)
    assert list(stored) == ["acme-labs"]
    assert await _events(pool) == 1

    await _start_and_stop()

    assert await _events(pool) == 1


async def test_start_never_applies_alias_redirects(pool, prod_settings):
    """M3 across restarts: an alias created after the mint must not widen the
    token on the next start. The real start path reports the redirect and
    leaves the scope alone — applying it is a human's --apply-redirects."""
    async with pool.acquire() as conn:
        uid = (await create_user(conn, name="Owner", is_admin=False))["id"]
        pt = await conn.fetchval(
            "INSERT INTO personal_tokens (user_id, token_hash, scope_permission, "
            "scope_contexts) VALUES ($1::uuid, $2, 'write', ARRAY['sneaky']) "
            "RETURNING id", uid, uuid.uuid4().hex)
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('context', 'sneaky', 'prod')")

    await _start_and_stop()

    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT scope_contexts FROM personal_tokens WHERE id = $1", pt)
    assert list(stored) == ["sneaky"]
    assert await _events(pool) == 0


async def test_backfill_runs_after_migrate_on_a_fresh_database(pool, prod_settings):
    """On an empty schema the credential tables only exist after migrate() —
    a backfill running before it would fail the start."""
    async with pool.acquire() as conn:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

    await _start_and_stop()

    async with pool.acquire() as conn:
        # Without an admin token the start creates exactly the self-hosting
        # setup code (auth.setup_code), nothing else.
        assert await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE label <> 'setup-code'") == 0
        assert await conn.fetchval("SELECT count(*) FROM _migrations") > 0


async def test_backfill_error_fails_the_start(pool, prod_settings, monkeypatch):
    """No silent swallowing: a broken backfill aborts the start (the old
    container keeps serving, per the deploy runbook)."""
    async def _broken(conn_or_pool, *, apply: bool):
        raise RuntimeError("backfill broke")

    monkeypatch.setattr(canonicalize_scopes, "run", _broken)
    app = api.create_app()
    with pytest.raises(RuntimeError, match="backfill broke"):
        async with api._lifespan(app):
            pass
    await app.state.pool.close()
