"""Migration guard (a58, plan 06afdc46 G16): the app protects its own data.

The app runs this on every start instead of a bare ``migrate()``:

1. Nothing pending → nothing happens (an ordinary restart costs nothing).
2. Pending migrations against an existing database → a fresh backup first. The
   app writes a row into ``_backup_requests``; the backup sidecar (which already
   dumps hourly, encrypted with age, into the server's local backup folder)
   picks it up, dumps and writes the result back. No backup within the timeout,
   or a failed one → MigrationBlocked: nothing is changed, the app does not start.
   A restart with the same pending set reuses a recent successful backup, so a
   crash loop does not dump on every attempt.
3. All pending migrations run in ONE transaction. Every table is counted before
   and after; a table that loses rows or disappears rolls everything back
   (MigrationBlocked) unless a pending file declares it on a header line:
       -- ocellio:allow-shrink: <table>[, <table>…]
   That line is visible in review: deliberate data removal is the owner's decision.

A fresh database (no applied migration yet) has nothing to lose and migrates
without a backup, so a new instance can start.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path

import asyncpg

from ocellio.db.migrate import _resolve_migrations_dir

log = logging.getLogger(__name__)

# Bookkeeping tables of the migrator itself; they change by design.
_OWN_TABLES = frozenset({"_migrations", "_backup_requests"})
# A successful backup of the same pending set this recent is reused (crash loop).
REUSE_WINDOW_S = 3600

_ALLOW_RE = re.compile(r"^--\s*ocellio:allow-shrink:\s*(.+)$")
_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS _backup_requests (
  id           uuid PRIMARY KEY,
  reason       text NOT NULL,
  requested_at timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  ok           boolean,
  file         text,
  sha256       text,
  error        text
)"""


class MigrationBlocked(RuntimeError):
    """Pending migrations were not applied; the database is unchanged."""


def parse_allow_shrink(sql: str) -> set[str]:
    """Tables a migration file declares it may shrink or drop (header lines only)."""
    tables: set[str] = set()
    for line in sql.splitlines():
        m = _ALLOW_RE.match(line.strip())
        if m:
            tables |= {t.strip() for t in m.group(1).split(",") if _TABLE_RE.match(t.strip())}
    return tables


async def _table_counts(conn: asyncpg.Connection) -> dict[str, int]:
    rows = await conn.fetch(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'")
    counts: dict[str, int] = {}
    for r in rows:
        name = r["table_name"]
        if name in _OWN_TABLES:
            continue
        counts[name] = await conn.fetchval(f'SELECT count(*) FROM public."{name}"')
    return counts


async def _pending(pool: asyncpg.Pool) -> tuple[list[Path], int]:
    async with pool.acquire() as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS _migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        # On every start, not only before a migration: the backup sidecar
        # reports each scheduled run here as well (task 06b1aa53, Settings → About).
        await conn.execute(_REQUESTS_DDL)
        done = {r["name"] for r in await conn.fetch("SELECT name FROM _migrations")}
    files = sorted(_resolve_migrations_dir().glob("*.sql"))
    return [p for p in files if p.name not in done], len(done)


async def _request_backup(pool: asyncpg.Pool, reason: str, timeout_s: float, poll_s: float) -> str:
    async with pool.acquire() as conn:
        await conn.execute(_REQUESTS_DDL)
        reused = await conn.fetchval(
            "SELECT file FROM _backup_requests WHERE reason = $1 AND ok "
            "AND finished_at > now() - make_interval(secs => $2) ORDER BY finished_at DESC LIMIT 1",
            reason, REUSE_WINDOW_S)
        if reused:
            log.warning("migration guard: reusing backup %s for %s", reused, reason)
            return reused
        rid = uuid.uuid4()
        await conn.execute("INSERT INTO _backup_requests (id, reason) VALUES ($1, $2)", rid, reason)
    log.warning("migration guard: backup requested (%s), waiting up to %ss", reason, timeout_s)
    deadline = time.monotonic() + timeout_s
    while True:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT finished_at, ok, file, error FROM _backup_requests WHERE id = $1", rid)
        if row["finished_at"] is not None:
            if row["ok"] and row["file"]:
                log.warning("migration guard: backup %s done", row["file"])
                return row["file"]
            raise MigrationBlocked(f"no backup: the sidecar reported a failure ({row['error']}); "
                                   "nothing was migrated")
        if time.monotonic() >= deadline:
            raise MigrationBlocked(f"no backup within {timeout_s}s (is the backup sidecar running?); "
                                   "nothing was migrated")
        await asyncio.sleep(poll_s)


async def migrate_guarded(pool: asyncpg.Pool, *, backup_required: bool, backup_timeout_s: float,
                          poll_s: float = 2.0) -> list[str]:
    """Apply pending migrations behind a backup and a row-count check. Returns
    the names applied; raises MigrationBlocked (database unchanged) otherwise."""
    pending, applied_before = await _pending(pool)
    if not pending:
        return []
    names = [p.name for p in pending]
    if backup_required and applied_before > 0:
        await _request_backup(pool, "pre-migration: " + ",".join(names), backup_timeout_s, poll_s)

    allowed: set[str] = set()
    async with pool.acquire() as conn:
        async with conn.transaction():
            before = await _table_counts(conn) if applied_before > 0 else {}
            for path in pending:
                sql = path.read_text()
                allowed |= parse_allow_shrink(sql)
                await conn.execute(sql)
                await conn.execute("INSERT INTO _migrations (name) VALUES ($1)", path.name)
            after = await _table_counts(conn)
            lost = []
            for table, n in sorted(before.items()):
                m = after.get(table)
                if (m is None or m < n) and table not in allowed:
                    lost.append(f"{table}: dropped" if m is None else f"{table}: {n} -> {m} rows")
            if lost:
                # Raising inside the transaction rolls every pending file back.
                raise MigrationBlocked("migration would lose data, rolled back: " + "; ".join(lost)
                                       + " (declare a deliberate loss with "
                                       "'-- ocellio:allow-shrink: <table>' in the migration)")
    log.warning("migration guard: applied %s", ", ".join(names))
    return names
