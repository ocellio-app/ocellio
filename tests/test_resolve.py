from ocellio.canon.resolve import resolve_label
from ocellio.canon.registry import register_value


async def _seed(conn, scope, value):
    await register_value(conn, scope, value)


async def test_key_collision_auto_maps(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _seed(conn, "context", "acme-labs")
            r = await resolve_label(conn, "context", "ACME Labs", strict=True)
    assert r.canonical == "acme-labs"
    assert any(h.kind == "auto_mapped" for h in r.hints)


async def test_alias_auto_maps(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _seed(conn, "context", "privat")
            await conn.execute(
                "INSERT INTO label_aliases (scope, surface_form, canonical) "
                "VALUES ('context','private','privat')")
            r = await resolve_label(conn, "context", "private", strict=True)
    assert r.canonical == "privat"
    assert any(h.kind == "auto_mapped" for h in r.hints)


async def test_near_match_hints_without_auto_map(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _seed(conn, "kind", "concept")
            r = await resolve_label(conn, "kind", "concepts", strict=False)
    assert r.canonical == "concepts"  # NOT auto-mapped
    assert any(h.kind == "near_match" and h.suggestion == "concept"
               for h in r.hints)


async def test_strict_new_context_hints(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            r = await resolve_label(conn, "context", "brandnew", strict=True)
    assert r.canonical == "brandnew"
    assert any(h.kind == "new_value" for h in r.hints)


async def test_nonstrict_new_kind_is_silent(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            r = await resolve_label(conn, "kind", "brandnewkind", strict=False)
    assert r.canonical == "brandnewkind"
    assert r.hints == []
