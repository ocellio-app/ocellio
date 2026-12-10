"""prod-audit HIGH: the asyncpg pool must carry a per-command timeout so a
query on a silently-dead connection cannot pin a pool slot forever and hang the
whole app. Verifies make_pool() applies settings.pool_command_timeout."""
import asyncio

import asyncpg
import pytest

from ocellio.db.pool import make_pool
from ocellio.settings import settings


async def test_make_pool_applies_command_timeout(pg_dsn, monkeypatch):
    monkeypatch.setattr(settings, "pool_command_timeout", 0.5)
    p = await make_pool(pg_dsn)
    try:
        with pytest.raises((asyncio.TimeoutError, asyncpg.QueryCanceledError)):
            async with p.acquire() as conn:
                # Sleeps far longer than the 0.5s command timeout — must be
                # cancelled instead of awaiting forever.
                await conn.execute("SELECT pg_sleep(5)")
    finally:
        await p.close()
