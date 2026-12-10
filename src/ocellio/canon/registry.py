import asyncpg
from ocellio.canon.canonical_key import canonical_key


async def observe(conn: asyncpg.Connection, scope: str, name: str) -> None:
    """Count an occurrence of a kind/relation in schema_registry."""
    await conn.execute(
        """INSERT INTO schema_registry (scope, name, observed_count,
                                        first_seen, last_seen)
           VALUES ($1, $2, 1, now(), now())
           ON CONFLICT (scope, name) DO UPDATE
             SET observed_count = schema_registry.observed_count + 1,
                 last_seen = now()""",
        scope, name)


async def register_value(conn: asyncpg.Connection, scope: str,
                         canonical: str) -> None:
    """Record a value's canonical_key so future writes can detect collisions.
    Also upserts a new context into `contexts`. Idempotent."""
    await conn.execute(
        """INSERT INTO canonical_keys (scope, key, canonical)
           VALUES ($1, $2, $3) ON CONFLICT (scope, key) DO NOTHING""",
        scope, canonical_key(canonical), canonical)
    if scope == "context":
        await conn.execute(
            "INSERT INTO contexts (name) VALUES ($1) ON CONFLICT DO NOTHING",
            canonical)
