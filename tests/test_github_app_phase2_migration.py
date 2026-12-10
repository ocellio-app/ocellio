"""Migration 0025 (GitHub App cutover, phase 2): the two OAuth tables are
dropped and every webhook_sources row with type='github' is revoked
(spec 2026-09-09 §8). Pattern: tests/test_github_app_migration.py.

The pool fixture has already run migrate(), so 0025 has already run in the test body.
Rows that a test inserts afterwards were never seen by the migration —
the revoke cases therefore re-run the file themselves.
"""
from pathlib import Path

import asyncpg
import pytest

REPO = Path(__file__).resolve().parents[1]
_SQL = (REPO / "migrations" / "0025_github_app_phase2.sql").read_text()

_DROPPED = {"github_connection", "github_oauth_app"}


async def _row(conn, source_id: str):
    return await conn.fetchrow(
        "SELECT enabled, revoked_at, secret_enc FROM webhook_sources WHERE id=$1::uuid",
        source_id)


@pytest.mark.asyncio
async def test_oauth_tables_are_dropped(pool):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
    assert _DROPPED & {r["table_name"] for r in rows} == set()


@pytest.mark.asyncio
async def test_github_sources_are_revoked(pool, seed_legacy_github_source):
    """Spec §8: revoke, not delete — the row stays as an audit record."""
    sid, _ = await seed_legacy_github_source(slug="cutover-me")
    async with pool.acquire() as conn:
        before = await _row(conn, sid)
        assert before["revoked_at"] is None and before["enabled"] is True
        await conn.execute(_SQL)
        after = await _row(conn, sid)
    assert after["revoked_at"] is not None and after["enabled"] is False


@pytest.mark.asyncio
async def test_generic_sources_are_untouched(pool):
    async with pool.acquire() as conn:
        sid = await conn.fetchval(
            "INSERT INTO webhook_sources (name, slug, type, secret_hash, "
            "scope_permission, target_context) "
            "VALUES ('CI','ci-survives','generic','deadbeef','write','dev') RETURNING id")
        await conn.execute(_SQL)
        row = await _row(conn, sid)
    assert row["revoked_at"] is None and row["enabled"] is True


@pytest.mark.asyncio
async def test_rerun_does_not_move_the_revocation_timestamp(pool, seed_legacy_github_source):
    """The guard clause AND (revoked_at IS NULL OR enabled) makes the file
    repeatable: a second run must not overwrite the cutover's audit trail with
    a new now()."""
    sid, _ = await seed_legacy_github_source(slug="rerun-me")
    async with pool.acquire() as conn:
        await conn.execute(_SQL)
        stamped = (await _row(conn, sid))["revoked_at"]
        await conn.execute(_SQL)
        again = (await _row(conn, sid))["revoked_at"]
    assert stamped is not None and again == stamped


@pytest.mark.asyncio
async def test_revoked_github_row_keeps_its_ciphertext(pool, seed_legacy_github_source):
    """0018's CHECK requires a secret_enc IS NOT NULL for type='github' — the
    migration must neither null the ciphertext field nor flip the type."""
    sid, _ = await seed_legacy_github_source(slug="check-holds")
    async with pool.acquire() as conn:
        await conn.execute(_SQL)
        row = await _row(conn, sid)
        assert row["secret_enc"] is not None
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            await conn.execute(
                "UPDATE webhook_sources SET secret_enc=NULL WHERE id=$1::uuid", sid)
