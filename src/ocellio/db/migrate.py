import os
from pathlib import Path
import asyncpg


def _resolve_migrations_dir() -> Path:
    env = os.environ.get("OCELLIO_MIGRATIONS_DIR")
    if env:
        return Path(env)
    candidates = [
        Path(__file__).resolve().parents[3] / "migrations",  # source tree (repo root)
        Path.cwd() / "migrations",                            # container WORKDIR /app
        Path("/app/migrations"),                              # explicit image path
    ]
    for c in candidates:
        if c.is_dir() and any(c.glob("*.sql")):
            return c
    return candidates[0]


MIGRATIONS_DIR = _resolve_migrations_dir()


async def migrate(pool: asyncpg.Pool) -> list[str]:
    """Apply *.sql migrations in filename order, each in its own transaction.
    Tracks applied files in a _migrations table. Returns names applied now."""
    migrations_dir = _resolve_migrations_dir()
    async with pool.acquire() as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS _migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in await conn.fetch("SELECT name FROM _migrations")}
    applied: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name in done:
            continue
        sql = path.read_text()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO _migrations (name) VALUES ($1)", path.name
                )
        applied.append(path.name)
    return applied


async def _run_cli() -> list[str]:
    from ocellio.db.migration_guard import migrate_guarded
    from ocellio.db.pool import make_pool
    from ocellio.settings import settings

    pool = await make_pool()
    try:
        return await migrate_guarded(pool, backup_required=settings.migration_backup_required,
                                     backup_timeout_s=settings.migration_backup_timeout_s)
    finally:
        await pool.close()


def main() -> None:
    """`python -m ocellio.db.migrate`: apply pending migrations to
    OCELLIO_DATABASE_URL behind the same guard as the app start (a58: backup
    first, one transaction, row-count check) and name each one. The restore
    drill runs it in the release image against a throwaway copy, with the
    backup wait switched off there."""
    import asyncio

    applied = asyncio.run(_run_cli())
    for name in applied:
        print(f"migrate: applied {name}")
    print(f"migrate: applied {len(applied)} migration(s)")


if __name__ == "__main__":
    main()
