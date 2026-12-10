"""AO1 (ADR-AO 06aef45b): users as principal table — DB shape and checks.

The CHECKs are the structural guarantee: an agent always has an owner and is
never admin, a human has no owner, a ceiling list is NULL or non-empty.
"""
import shutil
import uuid

import asyncpg
import pytest

from ocellio.auth.users import create_user


async def _human(conn, *, admin=False) -> str:
    u = await create_user(conn, name="H", is_admin=admin,
                          email=f"h{uuid.uuid4().hex}@x.test")
    return u["id"]


async def _insert(conn, **cols):
    cols.setdefault("name", "A")
    cols.setdefault("email", f"a{uuid.uuid4().hex}@x.test")
    keys = ", ".join(cols)
    params = ", ".join(f"${i}" for i in range(1, len(cols) + 1))
    return await conn.fetchval(
        f"INSERT INTO users ({keys}) VALUES ({params}) RETURNING id", *cols.values())


@pytest.mark.asyncio
async def test_existing_user_is_human_without_owner_or_ceiling(pool):
    async with pool.acquire() as conn:
        uid = await _human(conn)
        row = await conn.fetchrow(
            "SELECT principal_type, owner_id, ceiling_permission, ceiling_contexts, "
            "ceiling_kinds FROM users WHERE id=$1::uuid", uid)
    assert dict(row) == {"principal_type": "human", "owner_id": None,
                         "ceiling_permission": None, "ceiling_contexts": None,
                         "ceiling_kinds": None}


@pytest.mark.asyncio
async def test_agent_with_human_owner_is_accepted(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn)
        aid = await _insert(conn, principal_type="agent", owner_id=uuid.UUID(owner),
                            ceiling_permission="write", ceiling_contexts=["dev"])
    assert aid is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"principal_type": "agent"},                                   # no owner
    {"principal_type": "agent", "owner": True, "is_admin": True},  # agent admin
    {"principal_type": "human", "owner": True},                    # human with owner
    {"principal_type": "robot"},
    {"ceiling_contexts": []},
    {"ceiling_kinds": []},
    {"ceiling_permission": "root"},
])
async def test_invalid_principal_shapes_are_rejected(pool, bad):
    async with pool.acquire() as conn:
        owner = await _human(conn)
        cols = {k: v for k, v in bad.items() if k != "owner"}
        if bad.get("owner"):
            cols["owner_id"] = uuid.UUID(owner)
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert(conn, **cols)


@pytest.mark.asyncio
async def test_agent_cannot_own_itself(pool):
    async with pool.acquire() as conn:
        aid = uuid.uuid4()
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert(conn, id=aid, principal_type="agent", owner_id=aid)


@pytest.mark.asyncio
async def test_agent_cannot_be_promoted_by_sql(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn)
        aid = await _insert(conn, principal_type="agent", owner_id=uuid.UUID(owner))
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE users SET is_admin=true WHERE id=$1", aid)


@pytest.mark.asyncio
async def test_owner_with_agents_cannot_be_deleted(pool):
    """Users are never deleted (plan invariant); the FK makes it structural
    for owners: deleting one would orphan its agents."""
    async with pool.acquire() as conn:
        owner = await _human(conn)
        await _insert(conn, principal_type="agent", owner_id=uuid.UUID(owner))
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute("DELETE FROM users WHERE id=$1::uuid", owner)


@pytest.mark.asyncio
async def test_events_have_nullable_credential_columns(pool):
    async with pool.acquire() as conn:
        cols = {r["column_name"]: r["is_nullable"] for r in await conn.fetch(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name='events' AND column_name LIKE 'credential_%'")}
    assert cols == {"credential_kind": "YES", "credential_id": "YES"}


@pytest.mark.asyncio
async def test_0026_on_populated_db_keeps_every_row(pg_dsn, tmp_path, monkeypatch):
    """Upgrade path as in prod: data written under 0025, then 0026 runs through
    the migration guard (count check, one transaction). Nothing is lost, every
    old user becomes a human, old events keep NULL credentials."""
    from ocellio.db.migrate import _resolve_migrations_dir, migrate
    from ocellio.db.migration_guard import migrate_guarded
    from ocellio.db.pool import make_pool

    full = _resolve_migrations_dir()
    old = tmp_path / "old"
    old.mkdir()
    for f in sorted(full.glob("*.sql")):
        if f.name < "0026":
            shutil.copy(f, old / f.name)

    p = await make_pool(pg_dsn)
    try:
        async with p.acquire() as conn:
            await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        monkeypatch.setenv("OCELLIO_MIGRATIONS_DIR", str(old))
        await migrate(p)
        async with p.acquire() as conn:
            admin = await _human(conn, admin=True)
            await _human(conn)
            await conn.execute(
                "INSERT INTO events (id, event_type, target, target_id, payload, "
                "context, actor, source) VALUES ($1,'node_created','node',$2,'{}','dev',$3,'mcp')",
                uuid.uuid4(), uuid.uuid4(), admin)
        monkeypatch.setenv("OCELLIO_MIGRATIONS_DIR", str(full))
        applied = await migrate_guarded(p, backup_required=False, backup_timeout_s=1)
        async with p.acquire() as conn:
            users = await conn.fetch("SELECT principal_type, owner_id, is_admin FROM users")
            ev = await conn.fetchrow("SELECT credential_kind, credential_id FROM events")
    finally:
        await p.close()
    assert [a for a in applied if a.startswith("0026")] == ["0026_principals.sql"]
    assert len(users) == 2
    assert {(u["principal_type"], u["owner_id"]) for u in users} == {("human", None)}
    assert sorted(u["is_admin"] for u in users) == [False, True]
    assert dict(ev) == {"credential_kind": None, "credential_id": None}
