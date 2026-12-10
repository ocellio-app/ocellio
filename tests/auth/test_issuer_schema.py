"""koseki S1-07: migration 0031 — the pair (issuer, subject) on the principal,
unique, only on agents, set together; and its rollback."""
from __future__ import annotations

import uuid
from pathlib import Path

import asyncpg
import pytest

from ocellio.auth.users import create_user

ROOT = Path(__file__).resolve().parents[2] / "migrations"
UP = ROOT / "0031_issuer_identity.sql"
DOWN = ROOT / "rollback" / "0031_issuer_identity.sql"


async def _owner(conn) -> uuid.UUID:
    u = await create_user(conn, name="O", is_admin=False, email=f"o{uuid.uuid4().hex}@x.test")
    return uuid.UUID(u["id"])


async def _agent(conn, owner, **cols):
    return await conn.fetchval(
        "INSERT INTO users (name, email, principal_type, owner_id, issuer, subject) "
        "VALUES ('a', $1, 'agent', $2, $3, $4) RETURNING id",
        f"a{uuid.uuid4().hex}@x.test", owner, cols.get("issuer"), cols.get("subject"))


@pytest.mark.asyncio
async def test_the_pair_is_unique(pool):
    async with pool.acquire() as conn:
        owner = await _owner(conn)
        await _agent(conn, owner, issuer="https://i.test", subject="agt_1")
        await _agent(conn, owner, issuer="https://other.test", subject="agt_1")
        with pytest.raises(asyncpg.UniqueViolationError):
            await _agent(conn, owner, issuer="https://i.test", subject="agt_1")


@pytest.mark.parametrize("cols", [{"issuer": "https://i.test"}, {"subject": "agt_1"}])
@pytest.mark.asyncio
async def test_issuer_and_subject_come_together(pool, cols):
    async with pool.acquire() as conn:
        owner = await _owner(conn)
        with pytest.raises(asyncpg.CheckViolationError):
            await _agent(conn, owner, **cols)


@pytest.mark.asyncio
async def test_only_an_agent_carries_a_pair(pool):
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO users (name, email, issuer, subject) VALUES "
                "('h', $1, 'https://i.test', 'agt_2')", f"h{uuid.uuid4().hex}@x.test")


@pytest.mark.asyncio
async def test_rollback_removes_the_pair_and_the_migration_applies_again(pool):
    async with pool.acquire() as conn:
        owner = await _owner(conn)
        await _agent(conn, owner, issuer="https://i.test", subject="agt_3")
        await conn.execute(DOWN.read_text())
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name='users'")}
        assert not {"issuer", "subject"} & cols
        await conn.execute(UP.read_text())
        await _agent(conn, owner, issuer="https://i.test", subject="agt_3")
        with pytest.raises(asyncpg.UniqueViolationError):
            await _agent(conn, owner, issuer="https://i.test", subject="agt_3")
