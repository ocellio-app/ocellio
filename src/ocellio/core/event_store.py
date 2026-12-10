import json
import asyncpg
from ocellio.auth.credential import for_actor
from ocellio.domain.events import Event


async def append_event(conn: asyncpg.Connection, event: Event) -> int:
    """Append an event, returning its seq. If idempotency_key is set and an
    event with that key already exists, return the existing seq (no insert).
    Must be called inside a transaction (so the caller can attach a projection
    write to the same tx)."""
    if event.idempotency_key is not None:
        existing = await conn.fetchval(
            "SELECT seq FROM events WHERE idempotency_key = $1",
            event.idempotency_key,
        )
        if existing is not None:
            return existing
    # G10: which credential wrote this — only if it belongs to the actor.
    cred = for_actor(event.actor)
    try:
        return await conn.fetchval(
            """INSERT INTO events
                 (id, event_type, target, target_id, payload, context, actor,
                  source, confidence, caused_by, idempotency_key,
                  credential_kind, credential_id)
               VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12,$13)
               RETURNING seq""",
            event.id, event.event_type, event.target, event.target_id,
            json.dumps(event.payload), event.context, event.actor, event.source,
            event.confidence, event.caused_by, event.idempotency_key,
            cred.kind if cred else None, cred.id if cred else None,
        )
    except asyncpg.UniqueViolationError:
        if event.idempotency_key is not None:
            existing = await conn.fetchval(
                "SELECT seq FROM events WHERE idempotency_key = $1",
                event.idempotency_key,
            )
            if existing is not None:
                return existing
        raise
