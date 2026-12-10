from ocellio.canon.registry import observe, register_value


async def test_observe_increments_count(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await observe(conn, "kind", "concept")
            await observe(conn, "kind", "concept")
        row = await conn.fetchrow(
            "SELECT observed_count FROM schema_registry "
            "WHERE scope='kind' AND name='concept'")
    assert row["observed_count"] == 2


async def test_register_value_records_canonical_key(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await register_value(conn, "context", "acme-labs")
        row = await conn.fetchrow(
            "SELECT canonical FROM canonical_keys "
            "WHERE scope='context' AND key='acmelabs'")
    assert row["canonical"] == "acme-labs"


async def test_register_value_upserts_context(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await register_value(conn, "context", "acme-labs")
        row = await conn.fetchrow("SELECT name FROM contexts WHERE name='acme-labs'")
    assert row is not None
