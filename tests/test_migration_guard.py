"""Migration guard (a58, plan 06afdc46 G16): the app protects its own data.

Before pending migrations touch an existing database, a fresh encrypted backup
must exist (requested from the backup sidecar through _backup_requests). Then
all pending migrations run in ONE transaction; every table is counted before
and after, and a table that loses rows or disappears rolls everything back,
unless the migration file declares it with `-- ocellio:allow-shrink: <table>`.
"""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from ocellio.db import migrate as migrate_mod
from ocellio.db.migration_guard import (
    _REQUESTS_DDL, MigrationBlocked, migrate_guarded, parse_allow_shrink,
)

REAL = migrate_mod._resolve_migrations_dir()


@pytest.fixture
def migrations(tmp_path, monkeypatch):
    """A copy of the real migrations plus extra files the test adds."""
    d = tmp_path / "migrations"
    shutil.copytree(REAL, d)
    monkeypatch.setenv("OCELLIO_MIGRATIONS_DIR", str(d))

    def add(name: str, sql: str) -> Path:
        p = d / name
        p.write_text(sql)
        return p
    return add


async def _applied(pool) -> set[str]:
    async with pool.acquire() as conn:
        return {r["name"] for r in await conn.fetch("SELECT name FROM _migrations")}


async def _requests(pool) -> list[dict]:
    async with pool.acquire() as conn:
        if await conn.fetchval("SELECT to_regclass('_backup_requests')") is None:
            return []
        return [dict(r) for r in await conn.fetch("SELECT * FROM _backup_requests ORDER BY requested_at")]


async def _seed_contexts(pool, n: int = 3) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO contexts (name) SELECT 'ctx' || g FROM generate_series(1, $1) g "
            "ON CONFLICT DO NOTHING", n)


def _sidecar(pool, *, ok: bool = True, delay: float = 0.2):
    """Stands in for the backup sidecar: answers the first open request."""
    async def run():
        for _ in range(200):
            await asyncio.sleep(delay)
            async with pool.acquire() as conn:
                if await conn.fetchval("SELECT to_regclass('_backup_requests')") is None:
                    continue
                rid = await conn.fetchval(
                    "SELECT id FROM _backup_requests WHERE finished_at IS NULL ORDER BY requested_at LIMIT 1")
                if rid is None:
                    continue
                await conn.execute(
                    "UPDATE _backup_requests SET finished_at = now(), ok = $2, file = $3, sha256 = $4, "
                    "error = $5 WHERE id = $1", rid, ok,
                    "ocellio-one-20261118T170000Z.dump.age" if ok else None,
                    "a" * 64 if ok else None, None if ok else "pg_dump: connection refused")
                return
    return asyncio.create_task(run())


async def test_nothing_pending_needs_no_backup(pool, migrations):
    assert await migrate_guarded(pool, backup_required=True, backup_timeout_s=1) == []
    assert await _requests(pool) == []


async def test_every_start_creates_the_table_the_sidecar_reports_to(pool, migrations):
    """Task 06b1aa53: the sidecar reports each scheduled run, so the table must
    exist before the first migration ever asks for a backup."""
    async with pool.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS _backup_requests")
    assert await migrate_guarded(pool, backup_required=True, backup_timeout_s=1) == []
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT to_regclass('_backup_requests')") is not None


async def test_a_scheduled_report_is_never_taken_as_the_migration_backup(pool, migrations):
    migrations("9001_add_column.sql", "ALTER TABLE contexts ADD COLUMN note text;")
    async with pool.acquire() as conn:
        await conn.execute(_REQUESTS_DDL)
        await conn.execute(
            "INSERT INTO _backup_requests (id, reason, finished_at, ok, file) "
            "VALUES (gen_random_uuid(), 'scheduled', now(), true, 'hourly.dump.age')")
    with pytest.raises(MigrationBlocked, match="no backup"):
        await migrate_guarded(pool, backup_required=True, backup_timeout_s=1, poll_s=0.1)
    assert "9001_add_column.sql" not in await _applied(pool)


async def test_a_fresh_database_migrates_without_a_backup(pool, migrations):
    """Nothing to lose yet: a new instance must start without a sidecar dump."""
    async with pool.acquire() as conn:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    applied = await migrate_guarded(pool, backup_required=True, backup_timeout_s=1)
    assert len(applied) == len(list(REAL.glob("*.sql")))
    assert await _requests(pool) == []


async def test_no_backup_no_migration(pool, migrations):
    migrations("9001_add_column.sql", "ALTER TABLE contexts ADD COLUMN note text;")
    with pytest.raises(MigrationBlocked, match="no backup"):
        await migrate_guarded(pool, backup_required=True, backup_timeout_s=1, poll_s=0.1)
    assert "9001_add_column.sql" not in await _applied(pool)
    async with pool.acquire() as conn:
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'contexts'")}
    assert "note" not in cols
    reqs = await _requests(pool)
    assert len(reqs) == 1 and reqs[0]["finished_at"] is None
    assert "9001_add_column.sql" in reqs[0]["reason"]


async def test_a_failed_backup_blocks_the_migration(pool, migrations):
    migrations("9001_add_column.sql", "ALTER TABLE contexts ADD COLUMN note text;")
    task = _sidecar(pool, ok=False)
    with pytest.raises(MigrationBlocked, match="connection refused"):
        await migrate_guarded(pool, backup_required=True, backup_timeout_s=10, poll_s=0.1)
    await task
    assert "9001_add_column.sql" not in await _applied(pool)


async def test_backup_then_migration(pool, migrations):
    migrations("9001_add_column.sql", "ALTER TABLE contexts ADD COLUMN note text;")
    task = _sidecar(pool)
    applied = await migrate_guarded(pool, backup_required=True, backup_timeout_s=10, poll_s=0.1)
    await task
    assert applied == ["9001_add_column.sql"]
    reqs = await _requests(pool)
    assert len(reqs) == 1 and reqs[0]["ok"] is True


async def test_a_restart_reuses_the_backup_of_the_same_migrations(pool, migrations):
    """A crash loop must not dump on every restart: same pending set, recent
    successful backup → no new request."""
    migrations("9001_bad.sql", "ALTER TABLE no_such_table ADD COLUMN x int;")
    task = _sidecar(pool)
    with pytest.raises(Exception):
        await migrate_guarded(pool, backup_required=True, backup_timeout_s=10, poll_s=0.1)
    await task
    with pytest.raises(Exception):
        await migrate_guarded(pool, backup_required=True, backup_timeout_s=1, poll_s=0.1)
    assert len(await _requests(pool)) == 1


async def test_a_migration_that_loses_rows_is_rolled_back(pool, migrations):
    await _seed_contexts(pool)
    migrations("9001_ok.sql", "ALTER TABLE contexts ADD COLUMN note text;")
    migrations("9002_lossy.sql", "DELETE FROM contexts WHERE name LIKE 'ctx%';")
    with pytest.raises(MigrationBlocked, match=r"contexts: \d+ -> \d+"):
        await migrate_guarded(pool, backup_required=False, backup_timeout_s=1)
    applied = await _applied(pool)
    assert "9001_ok.sql" not in applied and "9002_lossy.sql" not in applied
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM contexts WHERE name LIKE 'ctx%'") == 3
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'contexts'")}
    assert "note" not in cols   # one transaction: the harmless first file is undone too


async def test_a_dropped_table_is_rolled_back(pool, migrations):
    migrations("9001_drop.sql", "DROP TABLE co_retrieval;")
    with pytest.raises(MigrationBlocked, match="co_retrieval: dropped"):
        await migrate_guarded(pool, backup_required=False, backup_timeout_s=1)
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT to_regclass('co_retrieval')") is not None


async def test_a_declared_loss_is_allowed(pool, migrations):
    await _seed_contexts(pool)
    migrations("9001_lossy.sql", "-- ocellio:allow-shrink: contexts, co_retrieval\n"
                                 "DELETE FROM contexts WHERE name LIKE 'ctx%';\nDROP TABLE co_retrieval;")
    applied = await migrate_guarded(pool, backup_required=False, backup_timeout_s=1)
    assert applied == ["9001_lossy.sql"]


async def test_a_declaration_only_covers_its_own_tables(pool, migrations):
    await _seed_contexts(pool)
    migrations("9001_lossy.sql", "-- ocellio:allow-shrink: co_retrieval\n"
                                 "DELETE FROM contexts WHERE name LIKE 'ctx%';")
    with pytest.raises(MigrationBlocked, match="contexts"):
        await migrate_guarded(pool, backup_required=False, backup_timeout_s=1)


async def test_an_error_in_a_later_file_undoes_all_pending(pool, migrations):
    migrations("9001_ok.sql", "CREATE TABLE guard_probe (id int);")
    migrations("9002_bad.sql", "ALTER TABLE no_such_table ADD COLUMN x int;")
    with pytest.raises(Exception):
        await migrate_guarded(pool, backup_required=False, backup_timeout_s=1)
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT to_regclass('guard_probe')") is None
    assert not {"9001_ok.sql", "9002_bad.sql"} & await _applied(pool)


def test_parse_allow_shrink():
    sql = ("-- 0099: drop the old tables\n"
           "-- ocellio:allow-shrink: github_connection, github_oauth_app\n"
           "--ocellio:allow-shrink:webhook_sources\n"
           "DROP TABLE github_connection; -- ocellio:allow-shrink: not_a_header\n")
    assert parse_allow_shrink(sql) == {"github_connection", "github_oauth_app", "webhook_sources"}
