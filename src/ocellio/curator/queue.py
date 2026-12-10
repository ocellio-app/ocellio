"""Curator trigger OUTBOX (curator_queue) — durable write-path event queue.

This module is intentionally dependency-light (no ocellio.core imports) so the
write path (core/nodes.py) can enqueue inside its write transaction without an
import cycle — curator.apply/consolidation import core, but this module does not.

`enqueue` is called by the write path immediately AFTER the node write commits
(autocommit, best-effort); the worker drains via `claim_batch` (FOR UPDATE SKIP
LOCKED) and `mark_processed`.

Latency: the enqueue also fires a Postgres `NOTIFY` so the worker wakes within
milliseconds (it LISTENs on `NOTIFY_CHANNEL`) instead of waiting for its next
poll — this is what makes the trigger genuinely event-driven (ADR: "kein Polling").
The outbox row stays the source of truth; a missed NOTIFY only delays the scan
until the worker's fallback poll.
"""
from __future__ import annotations

import asyncpg

# Worker LISTENs on this channel; enqueue NOTIFYs it. Payload-less by design —
# the signal just means "drain the queue", the rows say what to process.
NOTIFY_CHANNEL = "curator_trigger"


async def enqueue(conn: asyncpg.Connection, node_id, context: str) -> None:
    """Enqueue a curator trigger for a node, then NOTIFY the worker to wake it.
    Deduped: at most one PENDING row per node (partial unique index).

    At the write-path call site this runs in autocommit (post-commit), so the
    INSERT and the NOTIFY are two separate, best-effort statements — NOT one
    transaction. That is fine and intentional: the outbox row is the source of
    truth, the INSERT commits before the NOTIFY fires, so the worker can never
    receive a NOTIFY without the row already being visible; a lost NOTIFY only
    delays the scan to the worker's fallback poll."""
    await conn.execute(
        "INSERT INTO curator_queue (node_id, context) VALUES ($1, $2) "
        "ON CONFLICT (node_id) WHERE processed_at IS NULL DO NOTHING",
        node_id, context)
    await conn.execute("SELECT pg_notify($1, '')", NOTIFY_CHANNEL)


async def claim_batch(conn: asyncpg.Connection, limit: int = 20) -> list[dict]:
    """Claim up to `limit` unprocessed triggers, oldest first, locking them so
    concurrent workers skip them. MUST run inside a transaction held until the
    rows are marked processed."""
    rows = await conn.fetch(
        "SELECT id, node_id, context FROM curator_queue "
        "WHERE processed_at IS NULL ORDER BY id LIMIT $1 FOR UPDATE SKIP LOCKED",
        limit)
    return [dict(r) for r in rows]


async def mark_processed(conn: asyncpg.Connection, ids: list[int]) -> None:
    if not ids:
        return
    await conn.execute(
        "UPDATE curator_queue SET processed_at = now() WHERE id = ANY($1::bigint[])",
        ids)


async def pending_count(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM curator_queue WHERE processed_at IS NULL")
