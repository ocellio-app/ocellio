"""Migration 0024 (GitHub App, Phase 1, additive only): four tables, two indexes
and UNIQUE NULLS NOT DISTINCT on github_pushes(delivery_id, project_id) — plus the
two new Settings and the OCELLIO_WEBHOOK_ENC_KEY documentation guard
(Spec 2026-09-09 §5, §4 settings, §3.1). Pattern: tests/test_webhook_sources_migration.py."""
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

REPO = Path(__file__).resolve().parents[1]

_TABLES = {"github_app", "github_installations", "github_repos", "github_pushes"}


async def _tables(conn) -> set[str]:
    rows = await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
    return {r["table_name"] for r in rows}


async def _columns(conn, table: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1", table)
    return {r["column_name"] for r in rows}


async def _insert_push(conn, delivery_id: str, project_id) -> None:
    await conn.execute(
        "INSERT INTO github_pushes (delivery_id, project_id, repo, ref, branch, "
        "is_default_branch, commit_count, commits) "
        "VALUES ($1, $2::uuid, 'acme-org/ocellio', 'refs/heads/main', 'main', true, 1, "
        "'[]'::jsonb)",
        delivery_id, project_id)


async def test_0024_creates_github_app_tables(pool):
    async with pool.acquire() as conn:
        names = await _tables(conn)
    assert _TABLES <= names


async def test_0024_table_columns(pool):
    async with pool.acquire() as conn:
        app = await _columns(conn, "github_app")
        inst = await _columns(conn, "github_installations")
        repos = await _columns(conn, "github_repos")
        pushes = await _columns(conn, "github_pushes")
    assert app == {"id", "app_id", "slug", "name", "html_url", "owner_login",
                   "webhook_secret_enc", "ping_received_at", "created_by",
                   "created_at", "updated_at"}
    assert inst == {"installation_id", "account_login", "account_type",
                    "repository_selection", "suspended_at", "deleted_at",
                    "created_at", "updated_at"}
    assert repos == {"full_name", "installation_id", "added_at", "removed_at",
                     "last_push_at", "last_push_ref"}
    assert pushes == {"id", "delivery_id", "project_id", "repo", "ref", "branch",
                      "is_default_branch", "before_sha", "after_sha", "compare_url",
                      "pusher", "forced", "commit_count", "commits", "received_at"}


async def test_0024_github_pushes_indexes(pool):
    async with pool.acquire() as conn:
        idx = await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'github_pushes'")
    defs = {r["indexname"]: r["indexdef"] for r in idx}
    assert "github_pushes_project_idx" in defs
    assert "github_pushes_received_idx" in defs
    unique = [d for d in defs.values() if "UNIQUE" in d and "delivery_id" in d]
    assert len(unique) == 1, defs
    assert "NULLS NOT DISTINCT" in unique[0]


async def test_0024_pushes_unique_treats_null_project_as_equal(pool):
    """Spec §5/§6.3: (delivery_id, project_id) is UNIQUE NULLS NOT DISTINCT — an
    unassigned redelivery (project_id NULL) is a duplicate, while a fan-out of one
    delivery to two projects is allowed and a per-project redelivery is rejected."""
    p1, p2 = uuid4(), uuid4()
    async with pool.acquire() as conn:
        await _insert_push(conn, "d-1", None)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _insert_push(conn, "d-1", None)
        await _insert_push(conn, "d-2", p1)
        await _insert_push(conn, "d-2", p2)          # fan-out: OK
        with pytest.raises(asyncpg.UniqueViolationError):
            await _insert_push(conn, "d-2", p1)      # redelivery: duplicate
        n = await conn.fetchval("SELECT count(*) FROM github_pushes")
    assert n == 3


async def test_0024_check_constraints_and_fk(pool):
    async with pool.acquire() as conn:
        # github_app: single row, id pinned to 1
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO github_app (id, app_id, slug, name, html_url, webhook_secret_enc) "
                "VALUES (2, 1, 'ocellio', 'ocellio', 'https://github.com/apps/ocellio', "
                "'\\x00'::bytea)")
        await conn.execute(
            "INSERT INTO github_app (id, app_id, slug, name, html_url, webhook_secret_enc) "
            "VALUES (1, 1, 'ocellio', 'ocellio', 'https://github.com/apps/ocellio', "
            "'\\x00'::bytea)")
        # github_installations: repository_selection IN ('all','selected')
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO github_installations (installation_id, account_login, "
                "repository_selection) VALUES (10, 'acme-org', 'some')")
        await conn.execute(
            "INSERT INTO github_installations (installation_id, account_login, "
            "repository_selection) VALUES (10, 'acme-org', 'all')")
        # github_repos: full_name must be owner/name; installation must exist
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO github_repos (full_name, installation_id) VALUES ('noslash', 10)")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO github_repos (full_name, installation_id) "
                "VALUES ('acme-org/ocellio', 99)")
        await conn.execute(
            "INSERT INTO github_repos (full_name, installation_id) "
            "VALUES ('acme-org/ocellio', 10)")
        n = await conn.fetchval("SELECT count(*) FROM github_repos")
    assert n == 1


async def test_0024_sql_is_rerunnable(pool):
    """Spec §9: 0024 is idempotent — re-executing the file on a migrated DB is a no-op."""
    sql = (REPO / "migrations" / "0024_github_app.sql").read_text()
    async with pool.acquire() as conn:
        await conn.execute(sql)
        names = await _tables(conn)
    assert _TABLES <= names


def test_settings_have_github_app_fields():
    """Spec §4 settings: own body cap (5 MB) + per-minute limit for POST /hooks/github."""
    from ocellio.settings import settings
    assert settings.github_app_max_body_bytes == 5_000_000
    assert settings.github_app_rate_limit == 600
    # /hooks/generic keeps its own, smaller cap — the two must stay independent.
    assert settings.webhook_max_body_bytes == 1_000_000


def test_settings_github_app_fields_read_env(monkeypatch):
    from ocellio.settings import Settings
    monkeypatch.setenv("OCELLIO_GITHUB_APP_MAX_BODY_BYTES", "1234")
    monkeypatch.setenv("OCELLIO_GITHUB_APP_RATE_LIMIT", "7")
    s = Settings()
    assert s.github_app_max_body_bytes == 1234
    assert s.github_app_rate_limit == 7


def test_enc_key_documented_in_env_files():
    """Spec §3.1: OCELLIO_WEBHOOK_ENC_KEY was undocumented (prod-only knowledge). It
    must be generated by gen-env.sh, listed in .env.example, passed to the `app`
    service in the Coolify compose (only app touches ocellio.crypto) and named in
    the README's Develop section."""
    env_example = (REPO / ".env.example").read_text()
    gen_env = (REPO / "scripts" / "gen-env.sh").read_text()
    compose = (REPO / "deploy" / "coolify" / "docker-compose.yml").read_text()
    readme = (REPO / "README.md").read_text()
    assert "OCELLIO_WEBHOOK_ENC_KEY=" in env_example
    assert "Fernet.generate_key()" in gen_env
    assert "OCELLIO_WEBHOOK_ENC_KEY=${OCELLIO_WEBHOOK_ENC_KEY}" in gen_env
    assert compose.count("OCELLIO_WEBHOOK_ENC_KEY: ${OCELLIO_WEBHOOK_ENC_KEY}") == 1
    assert "OCELLIO_WEBHOOK_ENC_KEY" in readme
