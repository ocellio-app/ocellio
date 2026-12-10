"""
ocellio.auth.issuer_setup — switch the identity issuer on at startup and off
at shutdown (koseki S1-07).

A half or invalid configuration, or an owner email that names no active
person, logs one clear error and leaves the mode off: ocellio starts and works
as without the issuer. Discovery then runs in the background; the start never
waits for the issuer.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

import asyncpg

from ocellio.auth.issuer import IssuerRuntime, set_runtime
from ocellio.auth.issuer_config import IssuerConfigError, load_issuer_config

log = logging.getLogger("ocellio.auth.issuer")


async def start_issuer(pool: asyncpg.Pool, settings) -> tuple[IssuerRuntime, asyncio.Task] | None:
    """The running issuer (runtime, discovery task), or None when off."""
    try:
        config = load_issuer_config(settings)
    except IssuerConfigError as exc:
        log.error("identity issuer stays off: %s", exc)
        return None
    if config is None:
        return None
    async with pool.acquire() as conn:
        owner_id = await conn.fetchval(
            "SELECT id FROM users WHERE lower(email) = lower($1) "
            "AND principal_type = 'human' AND is_active", config.owner_email)
    if owner_id is None:
        log.error("identity issuer stays off: OCELLIO_IDENTITY_OWNER_EMAIL names no "
                  "active person in this ocellio")
        return None
    runtime = IssuerRuntime(config, owner_id=str(owner_id))
    set_runtime(runtime)
    task = asyncio.create_task(runtime.discover_forever(), name="identity-issuer-discovery")
    log.info("identity issuer on: %s (discovery in the background)", config.issuer)
    return runtime, task


async def stop_issuer(started: tuple[IssuerRuntime, asyncio.Task] | None) -> None:
    if started is None:
        return
    runtime, task = started
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    set_runtime(None)
    await runtime.aclose()
