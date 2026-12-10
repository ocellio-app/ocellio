"""koseki S1-07 web: an agent from the identity issuer under "My agents" —
shown with its agent id and origin, no token rotation (it has no ocellio
token), and its rights can be narrowed, never widened."""
import uuid

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME

SUB = "agt_01JDQ7M4X2ABCDEFGHJKMNPQRS"


async def _issuer_agent(pool, owner: str) -> str:
    async with pool.acquire() as conn:
        return str(await conn.fetchval(
            "INSERT INTO users (name, email, principal_type, owner_id, ceiling_permission, "
            "ceiling_contexts, issuer, subject) VALUES ('misty', $1, 'agent', $2::uuid, "
            "'write', ARRAY['dev','lab'], 'https://issuer.test', $3) RETURNING id",
            f"agent+{uuid.uuid4().hex}@internal.ocellio", owner, SUB))


@pytest.mark.asyncio
async def test_my_agents_shows_the_issuer_agent_without_rotation(
        client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    aid = await _issuer_agent(pool, uid)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/agents")
    assert r.status_code == 200 and "misty" in r.text and SUB in r.text
    assert "from the identity issuer" in r.text
    assert f'action="/agents/{aid}/ceiling"' in r.text
    assert f'action="/agents/{aid}/rotate"' not in r.text
    assert f'action="/agents/{aid}/deactivate"' in r.text


@pytest.mark.asyncio
async def test_narrowing_the_issuer_agent_and_never_widening(
        client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    aid = await _issuer_agent(pool, uid)
    cookies = {COOKIE_NAME: await mint_session(uid), CSRF_COOKIE: "t"}
    async with client_factory(cookies) as c:
        narrow = await c.post(f"/agents/{aid}/ceiling", data={
            "csrf_token": "t", "permission": "read", "scope_contexts": ["dev"]})
        wider = await c.post(f"/agents/{aid}/ceiling", data={
            "csrf_token": "t", "permission": "write"})
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT ceiling_permission, ceiling_contexts FROM users "
                                  "WHERE id=$1::uuid", aid)
        ev = await conn.fetchval("SELECT count(*) FROM auth_events WHERE user_id=$1::uuid "
                                 "AND event_type='ceiling_changed'", aid)
    assert narrow.status_code == wider.status_code == 303
    assert (row["ceiling_permission"], row["ceiling_contexts"]) == ("read", ["dev"])
    assert ev == 1


@pytest.mark.asyncio
async def test_another_persons_agent_cannot_be_touched(
        client_factory, seed_user, mint_session, pool):
    owner, other = await seed_user(), await seed_user()
    aid = await _issuer_agent(pool, owner)
    cookies = {COOKIE_NAME: await mint_session(other), CSRF_COOKIE: "t"}
    async with client_factory(cookies) as c:
        await c.post(f"/agents/{aid}/ceiling", data={"csrf_token": "t", "permission": "read"})
    async with pool.acquire() as conn:
        perm = await conn.fetchval("SELECT ceiling_permission FROM users WHERE id=$1::uuid", aid)
    assert perm == "write"


@pytest.mark.asyncio
async def test_own_agents_keep_their_page_unchanged(client_factory, seed_user, mint_session, pool):
    """Criterion 1: without an issuer nothing changes for agents created here."""
    from ocellio.auth.agents import create_agent
    uid = await seed_user()
    async with pool.acquire() as conn:
        aid, _plain = await create_agent(conn, owner_id=uid, name="laptop-claude",
                                         permission="write", contexts=None, kinds=None,
                                         expires_at=None)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/agents")
    assert f'action="/agents/{aid}/rotate"' in r.text
    assert f'action="/agents/{aid}/ceiling"' not in r.text
    assert "from the identity issuer" not in r.text
