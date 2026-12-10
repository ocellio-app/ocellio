"""AO3 web: /einstellungen „My agents“ + profile, admin /users/{id} (rename,
ceiling, owner), display names, CSRF and admin gates."""
import uuid

import pytest

from ocellio.auth.agents import create_agent
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.users import create_user


async def _cookies(mint_session, uid):
    return {COOKIE_NAME: await mint_session(uid), CSRF_COOKIE: "t"}


@pytest.mark.asyncio
async def test_settings_shows_agents_and_profile(client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    async with pool.acquire() as conn:
        await create_agent(conn, owner_id=uid, name="laptop-claude", permission="write",
                           contexts=None, kinds=None, expires_at=None)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/agents")
        prof = await c.get("/settings/profile")
    assert r.status_code == 200 and prof.status_code == 200
    assert 'id="agents"' in r.text and 'id="profile"' in prof.text
    assert "laptop-claude" in r.text and 'action="/agents/create"' in r.text
    assert 'name="expires_in_days" type="number" min="1" max="3650"\n                 value="90"' in r.text


@pytest.mark.asyncio
async def test_agent_create_route_shows_token_once(client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    async with client_factory(await _cookies(mint_session, uid)) as c:
        r = await c.post("/agents/create", data={"csrf_token": "t", "name": "bot",
                                                 "permission": "write",
                                                 "expires_in_days": "90"})
    assert r.status_code == 303 and r.headers["location"] == "/settings/agents"
    assert "pt_" in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT principal_type, owner_id::text AS owner "
                                  "FROM users WHERE name='bot' AND owner_id=$1::uuid", uid)
    assert row["principal_type"] == "agent" and row["owner"] == uid


@pytest.mark.asyncio
async def test_agent_create_requires_csrf(client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.post("/agents/create", data={"name": "bot", "permission": "write"})
    assert r.status_code == 403
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM users WHERE owner_id=$1::uuid", uid) == 0


@pytest.mark.asyncio
async def test_agent_create_refusal_is_flashed(client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    async with client_factory(await _cookies(mint_session, uid)) as c:
        r = await c.post("/agents/create", data={"csrf_token": "t", "name": "bot",
                                                 "permission": "admin"})
    assert r.status_code == 303 and "pt_" not in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM users WHERE owner_id=$1::uuid", uid) == 0


@pytest.mark.asyncio
async def test_rotate_and_deactivate_routes_owner_scoped(client_factory, seed_user,
                                                        mint_session, pool):
    alice = await seed_user()
    mallory = await seed_user()
    async with pool.acquire() as conn:
        aid, _ = await create_agent(conn, owner_id=alice, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
    async with client_factory(await _cookies(mint_session, mallory)) as c:
        r1 = await c.post(f"/agents/{aid}/deactivate", data={"csrf_token": "t"})
    async with client_factory(await _cookies(mint_session, alice)) as c:
        r2 = await c.post(f"/agents/{aid}/rotate", data={"csrf_token": "t",
                                                         "expires_in_days": ""})
        r3 = await c.post(f"/agents/{aid}/deactivate", data={"csrf_token": "t"})
    assert "pt_" not in r1.headers.get("set-cookie", "")
    assert "pt_" in r2.headers.get("set-cookie", "")
    assert r3.status_code == 303
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT is_active FROM users WHERE id=$1::uuid", aid) is False


@pytest.mark.asyncio
async def test_profile_rename_self(client_factory, seed_user, mint_session, pool):
    uid = await seed_user()
    async with client_factory(await _cookies(mint_session, uid)) as c:
        r = await c.post("/settings/profile", data={"csrf_token": "t", "name": "Robin",
                                                         "email": "robin@x.test"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name, email FROM users WHERE id=$1::uuid", uid)
        n = await conn.fetchval("SELECT count(*) FROM auth_events WHERE user_id=$1::uuid "
                                "AND event_type='user_renamed'", uid)
    assert (row["name"], row["email"], n) == ("Robin", "robin@x.test", 1)


# ---- admin ----------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix", [("get", ""), ("post", "/rename"),
                                            ("post", "/ceiling"), ("post", "/owner")])
async def test_user_detail_routes_admin_only(client_factory, seed_user, mint_session,
                                             method, suffix):
    user = await seed_user()
    other = await seed_user()
    async with client_factory(await _cookies(mint_session, user)) as c:
        r = await getattr(c, method)(f"/users/{other}{suffix}",
                                     **({"data": {"csrf_token": "t", "name": "x"}}
                                        if method == "post" else {}))
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_users_list_shows_type_and_owner(client_factory, seed_user, mint_session, pool):
    admin = await seed_user(is_admin=True)
    async with pool.acquire() as conn:
        alice = (await create_user(conn, name="Alice", is_admin=False,
                                   email=f"a{uuid.uuid4().hex}@x.test"))["id"]
        aid, _ = await create_agent(conn, owner_id=alice, name="laptopbot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
    async with client_factory({COOKIE_NAME: await mint_session(admin)}) as c:
        r = await c.get("/users")
        d = await c.get(f"/users/{aid}")
    assert r.status_code == 200 and "<th>Type</th><th>Owner</th>" in r.text
    assert f'href="/users/{aid}">laptopbot</a>' in r.text
    assert f'href="/users/{alice}">Alice</a>' in r.text
    assert d.status_code == 200 and 'action="/users/' in d.text and "History" in d.text


@pytest.mark.asyncio
async def test_admin_rename_ceiling_owner(client_factory, seed_user, mint_session, pool):
    admin = await seed_user(is_admin=True)
    alice = await seed_user()
    async with pool.acquire() as conn:
        aid, _ = await create_agent(conn, owner_id=alice, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
    async with client_factory(await _cookies(mint_session, admin)) as c:
        r1 = await c.post(f"/users/{alice}/rename", data={"csrf_token": "t", "name": "Alice",
                                                          "email": "alice@x.test"})
        r2 = await c.post(f"/users/{alice}/ceiling", data={"csrf_token": "t",
                                                           "permission": "read",
                                                           "scope_contexts": ["dev"]})
        r3 = await c.post(f"/users/{aid}/owner", data={"csrf_token": "t", "owner_id": admin})
        r4 = await c.post(f"/users/{admin}/ceiling", data={"csrf_token": "t",
                                                           "permission": "read"})
    assert all(r.status_code == 303 for r in (r1, r2, r3, r4))
    assert r1.headers["location"] == f"/users/{alice}"
    async with pool.acquire() as conn:
        a = await conn.fetchrow("SELECT name, ceiling_permission, ceiling_contexts "
                                "FROM users WHERE id=$1::uuid", alice)
        owner = await conn.fetchval("SELECT owner_id::text FROM users WHERE id=$1::uuid", aid)
        admin_ceiling = await conn.fetchval(
            "SELECT ceiling_permission FROM users WHERE id=$1::uuid", admin)
    assert (a["name"], a["ceiling_permission"], list(a["ceiling_contexts"])) == \
        ("Alice", "read", ["dev"])
    assert owner == admin and admin_ceiling is None


@pytest.mark.asyncio
async def test_admin_detail_requires_csrf(client_factory, seed_user, mint_session, pool):
    admin = await seed_user(is_admin=True)
    alice = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(admin)}) as c:
        r = await c.post(f"/users/{alice}/rename", data={"name": "Evil"})
    assert r.status_code == 403
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT name FROM users WHERE id=$1::uuid", alice) != "Evil"


@pytest.mark.asyncio
async def test_unknown_user_detail_404(client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    async with client_factory({COOKIE_NAME: await mint_session(admin)}) as c:
        r = await c.get(f"/users/{uuid.uuid4()}")
        r2 = await c.get("/users/not-a-uuid")
    assert r.status_code == 404 and r2.status_code == 404


@pytest.mark.asyncio
async def test_auth_audit_names_agent_with_owner(client_factory, seed_user, mint_session, pool):
    admin = await seed_user(is_admin=True)
    async with pool.acquire() as conn:
        alice = (await create_user(conn, name="Alice", is_admin=False,
                                   email=f"a{uuid.uuid4().hex}@x.test"))["id"]
        await create_agent(conn, owner_id=alice, name="laptopbot", permission="read",
                           contexts=None, kinds=None, expires_at=None)
    async with client_factory({COOKIE_NAME: await mint_session(admin)}) as c:
        r = await c.get("/audit/auth?event_type=agent_created")
    assert r.status_code == 200 and "laptopbot (Alice)" in r.text
