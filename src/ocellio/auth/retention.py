"""ocellio.auth.retention — how long auth_events are kept (task 06aca2a7).

owner 2026-11-28: "180 days". auth_events hold sign-ins, failed attempts and
admin actions with IP address and user agent — personal data that must not
pile up forever, yet half a year back is what a late-found incident needs
(the October 2026 forensics looked back about 4.5 months).

The curator worker calls purge_old_auth_events once a day
(settings.auth_events_retention_days; 0 or less keeps everything). Rows go
in batches so one pass never holds a long lock on the table.
"""
from __future__ import annotations

import asyncpg

_BATCH = 5000


async def purge_old_auth_events(pool: asyncpg.Pool, *, days: int,
                                batch: int = _BATCH) -> int:
    """Delete auth_events older than `days`; return how many rows went."""
    if days <= 0:
        return 0
    total = 0
    while True:
        async with pool.acquire() as conn:
            status = await conn.execute(
                """DELETE FROM auth_events WHERE seq IN (
                       SELECT seq FROM auth_events
                        WHERE created_at < now() - make_interval(days => $1)
                        ORDER BY seq LIMIT $2)""",
                days, batch)
        n = int(status.split()[-1])
        total += n
        if n < batch:
            return total
