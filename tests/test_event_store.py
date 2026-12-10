from uuid import uuid4
import json

import pytest
from pydantic import ValidationError

from ocellio.core.event_store import append_event
from ocellio.domain.events import Event
from ocellio.domain.ids import new_id


def _evt(**over):
    base = dict(id=new_id(), event_type="node_created", target="node",
               target_id=uuid4(), payload={"title": "x"}, context="dev",
               actor="agent:test", source="agent")
    base.update(over)
    return Event(**base)


async def test_append_returns_seq(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            seq = await append_event(conn, _evt())
    assert isinstance(seq, int) and seq > 0


async def test_append_persists_row(pool):
    e = _evt()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await append_event(conn, e)
        row = await conn.fetchrow("SELECT * FROM events WHERE id = $1", e.id)
    assert row["event_type"] == "node_created"
    assert json.loads(row["payload"]) == {"title": "x"}


async def test_idempotent_replay_returns_original_seq(pool):
    e = _evt(idempotency_key="k1")
    async with pool.acquire() as conn:
        async with conn.transaction():
            seq1 = await append_event(conn, e)
        async with conn.transaction():
            seq2 = await append_event(conn, _evt(idempotency_key="k1"))
        count = await conn.fetchval(
            "SELECT count(*) FROM events WHERE idempotency_key = 'k1'")
    assert seq1 == seq2
    assert count == 1


async def test_event_accepts_github_source(pool):
    """Spec 2026-09-09 §4/§7: GitHub-App webhook writes carry actor="github",
    source="github" — the Source literal must admit it."""
    e = _evt(actor="github", source="github")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await append_event(conn, e)
        row = await conn.fetchrow("SELECT actor, source FROM events WHERE id = $1", e.id)
    assert (row["actor"], row["source"]) == ("github", "github")


def test_event_rejects_unknown_source():
    """The literal stays closed — an arbitrary host name is not a Source."""
    with pytest.raises(ValidationError):
        _evt(source="gitlab")
