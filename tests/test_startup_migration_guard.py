"""a58: the REAL production lifespan migrates only behind the guard.

With a pending migration and no backup sidecar answering, the app must refuse
to start and leave the database untouched (plan 06afdc46 G16).
"""
from __future__ import annotations

import shutil

import pytest

from ocellio import api
from ocellio.db import migrate as migrate_mod
from ocellio.db.migration_guard import MigrationBlocked
from ocellio.settings import settings


@pytest.fixture
def prod_settings(pg_dsn, monkeypatch):
    monkeypatch.setattr(settings, "database_url", pg_dsn)
    monkeypatch.setattr(settings, "stub_sidecar", True)
    monkeypatch.setattr(settings, "admin_token_hash", "")
    monkeypatch.setattr(settings, "migration_backup_timeout_s", 1)


def test_the_guard_is_on_by_default():
    from ocellio.settings import Settings
    assert Settings().migration_backup_required is True


async def test_start_without_backup_does_not_migrate(pool, prod_settings, tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    shutil.copytree(migrate_mod._resolve_migrations_dir(), d)
    (d / "9001_add_column.sql").write_text("ALTER TABLE contexts ADD COLUMN note text;")
    monkeypatch.setenv("OCELLIO_MIGRATIONS_DIR", str(d))
    with pytest.raises(MigrationBlocked):
        async with api._lifespan(api.create_app()):
            pass
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM _migrations WHERE name = '9001_add_column.sql'") == 0


async def test_start_without_pending_migrations_needs_no_sidecar(pool, prod_settings):
    async with api._lifespan(api.create_app()):
        pass


def test_production_compose_never_switches_the_guard_off():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    compose = (repo / "deploy" / "coolify" / "docker-compose.yml").read_text()
    assert "OCELLIO_MIGRATION_BACKUP_REQUIRED" not in compose
