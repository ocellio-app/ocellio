"""G10 (plan 06afdc46): events record which credential wrote them."""
import uuid

import pytest

from ocellio.auth import credential
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.core.event_store import append_event
from ocellio.domain.events import Event


@pytest.fixture(autouse=True)
def _clean():
    credential.clear()
    yield
    credential.clear()


def _event(actor: str) -> Event:
    return Event(id=uuid.uuid4(), event_type="node_created", target="node",
                 target_id=uuid.uuid4(), payload={}, context="dev", actor=actor,
                 source="agent")


async def _stamp(conn, seq):
    return dict(await conn.fetchrow(
        "SELECT credential_kind, credential_id FROM events WHERE seq=$1", seq))


@pytest.mark.asyncio
async def test_token_write_is_stamped_with_token_id(pool):
    async with pool.acquire() as conn:
        u = await create_user(conn, name="U", is_admin=False,
                              email=f"u{uuid.uuid4().hex}@x.test")
        plain = generate_personal_token()
        tok = await create_personal_token(conn, user_id=u["id"], token_hash=hash_token(plain),
                                          scope=Scope(permission="write"), label="laptop")
        auth = await resolve_scope_from_token(conn, plain)
        async with conn.transaction():
            seq = await append_event(conn, _event(auth.actor_id))
        got = await _stamp(conn, seq)
    assert got == {"credential_kind": "pt", "credential_id": uuid.UUID(str(tok["id"]))}


@pytest.mark.asyncio
async def test_write_under_another_actor_is_not_stamped(pool):
    """A curator/webhook write in the same task must not be attributed to
    the caller's token."""
    credential.set_current(str(uuid.uuid4()), "pt", str(uuid.uuid4()))
    async with pool.acquire() as conn:
        async with conn.transaction():
            seq = await append_event(conn, _event("curator"))
        got = await _stamp(conn, seq)
    assert got == {"credential_kind": None, "credential_id": None}


@pytest.mark.asyncio
async def test_no_credential_leaves_columns_null(pool):
    async with pool.acquire() as conn:
        async with conn.transaction():
            seq = await append_event(conn, _event(str(uuid.uuid4())))
        got = await _stamp(conn, seq)
    assert got == {"credential_kind": None, "credential_id": None}


@pytest.mark.asyncio
async def test_session_write_is_stamped_as_session(pool):
    uid = str(uuid.uuid4())
    credential.set_current(uid, "session", None)
    async with pool.acquire() as conn:
        async with conn.transaction():
            seq = await append_event(conn, _event(uid))
        got = await _stamp(conn, seq)
    assert got == {"credential_kind": "session", "credential_id": None}
