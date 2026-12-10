"""AO3 backend: self-service agents (E2, E7, G3, G7), rename (G6), ceiling,
owner change + history (E4, G9), retention (G12), display "<Agent> (<Owner>)"."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ocellio.auth import auth_events
from ocellio.auth.agents import (
    AgentRefused,
    create_agent,
    deactivate_agent,
    list_agents,
    parse_lifetime,
    rotate_agent_token,
)
from ocellio.auth.principals_admin import (
    PrincipalChangeRefused,
    owner_history,
    rename_user,
    set_ceiling,
    set_owner,
)
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.roles import RoleChangeRefused, set_role
from ocellio.auth.scope import Scope
from ocellio.auth.users import create_user
from ocellio.web.actors import user_names


async def _human(conn, name="H", admin=False, **ceiling) -> str:
    u = await create_user(conn, name=name, is_admin=admin,
                          email=f"h{uuid.uuid4().hex}@x.test")
    for col, val in ceiling.items():
        await conn.execute(f"UPDATE users SET {col}=$2 WHERE id=$1::uuid", u["id"], val)
    return u["id"]


async def _events(conn, uid, etype):
    return await conn.fetch("SELECT actor, detail FROM auth_events WHERE user_id=$1::uuid "
                            "AND event_type=$2 ORDER BY seq", uid, etype)


# ---- create / token ------------------------------------------------------- #

@pytest.mark.asyncio
async def test_create_agent_token_works_and_is_logged(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn, "alice")
        exp = parse_lifetime("90")
        aid, plain = await create_agent(conn, owner_id=alice, name="laptop-claude",
                                        permission="write", contexts=["dev"], kinds=None,
                                        expires_at=exp)
        auth = await resolve_scope_from_token(conn, plain)
        row = await conn.fetchrow("SELECT principal_type, owner_id::text, is_admin "
                                  "FROM users WHERE id=$1::uuid", aid)
        ev = await _events(conn, aid, "agent_created")
        toks = await conn.fetch("SELECT label, expires_at FROM personal_tokens "
                                "WHERE user_id=$1::uuid", aid)
    assert auth.actor_id == aid and auth.principal_type == "agent"
    assert auth.scope == Scope("write", contexts=["dev"])
    assert (row["principal_type"], row["owner_id"], row["is_admin"]) == ("agent", alice, False)
    assert len(ev) == 1 and ev[0]["actor"] == alice
    assert len(toks) == 1 and toks[0]["label"] == "agent"
    assert timedelta(days=89) < toks[0]["expires_at"] - datetime.now(timezone.utc) <= timedelta(days=90)


@pytest.mark.parametrize("raw, unlimited", [("", True), ("  ", True), ("3650", False)])
def test_lifetime_blank_is_unlimited(raw, unlimited):
    assert (parse_lifetime(raw) is None) is unlimited


@pytest.mark.parametrize("raw", ["0", "3651", "x"])
def test_lifetime_out_of_range_refused(raw):
    with pytest.raises(AgentRefused):
        parse_lifetime(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("ceiling, permission, contexts, code", [
    ({}, "admin", None, "invalid_permission"),
    ({"ceiling_permission": "read"}, "write", None, "above_ceiling"),
    ({"ceiling_contexts": ["dev"]}, "read", None, "above_ceiling"),
    ({"ceiling_contexts": ["dev"]}, "read", ["dev", "privat"], "above_ceiling"),
])
async def test_agent_rights_stay_within_owner_ceiling(pool, ceiling, permission, contexts, code):
    async with pool.acquire() as conn:
        owner = await _human(conn, **ceiling)
        with pytest.raises(AgentRefused) as exc:
            await create_agent(conn, owner_id=owner, name="bot", permission=permission,
                               contexts=contexts, kinds=None, expires_at=None)
        n = await conn.fetchval("SELECT count(*) FROM users WHERE owner_id=$1::uuid", owner)
    assert exc.value.code == code and n == 0


@pytest.mark.asyncio
async def test_agent_cannot_own_agents_and_bad_name_refused(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        aid, _ = await create_agent(conn, owner_id=alice, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
        with pytest.raises(AgentRefused, match="active person"):
            await create_agent(conn, owner_id=aid, name="sub", permission="read",
                               contexts=None, kinds=None, expires_at=None)
        with pytest.raises(AgentRefused) as exc:
            await create_agent(conn, owner_id=alice, name="<b>", permission="read",
                               contexts=None, kinds=None, expires_at=None)
    assert exc.value.code == "invalid_name"


@pytest.mark.asyncio
async def test_rotate_replaces_the_one_token(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        aid, old = await create_agent(conn, owner_id=alice, name="bot", permission="write",
                                      contexts=["dev"], kinds=None, expires_at=None)
        new = await rotate_agent_token(conn, owner_id=alice, agent_id=aid,
                                       expires_at=parse_lifetime("30"))
        assert await resolve_scope_from_token(conn, old) is None
        auth = await resolve_scope_from_token(conn, new)
        active = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid "
            "AND revoked_at IS NULL", aid)
    assert auth.scope == Scope("write", contexts=["dev"]) and active == 1


@pytest.mark.asyncio
async def test_other_people_cannot_touch_my_agent(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        mallory = await _human(conn)
        aid, _ = await create_agent(conn, owner_id=alice, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
        with pytest.raises(AgentRefused, match="not found"):
            await rotate_agent_token(conn, owner_id=mallory, agent_id=aid, expires_at=None)
        with pytest.raises(AgentRefused, match="not found"):
            await deactivate_agent(conn, owner_id=mallory, agent_id=aid)
        assert await list_agents(conn, mallory) == []


@pytest.mark.asyncio
async def test_deactivate_switches_off_and_revokes(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        aid, plain = await create_agent(conn, owner_id=alice, name="bot",
                                        permission="read", contexts=None, kinds=None,
                                        expires_at=None)
        assert await deactivate_agent(conn, owner_id=alice, agent_id=aid) is True
        assert await deactivate_agent(conn, owner_id=alice, agent_id=aid) is False
        assert await resolve_scope_from_token(conn, plain) is None
        with pytest.raises(AgentRefused):
            await rotate_agent_token(conn, owner_id=alice, agent_id=aid, expires_at=None)
        assert len(await _events(conn, aid, "user_deactivated")) == 1


@pytest.mark.asyncio
async def test_list_flags_expiring_tokens(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        await create_agent(conn, owner_id=alice, name="soon", permission="read",
                           contexts=None, kinds=None, expires_at=parse_lifetime("10"))
        await create_agent(conn, owner_id=alice, name="later", permission="read",
                           contexts=None, kinds=None, expires_at=parse_lifetime("90"))
        await create_agent(conn, owner_id=alice, name="forever", permission="read",
                           contexts=None, kinds=None, expires_at=None)
        agents = {a["name"]: a for a in await list_agents(conn, alice)}
    assert agents["soon"]["expiring_soon"] is True
    assert agents["later"]["expiring_soon"] is False
    assert agents["forever"]["expiring_soon"] is False
    assert all(a["has_token"] for a in agents.values())


# ---- rename (G6) ---------------------------------------------------------- #

@pytest.mark.asyncio
async def test_rename_logs_old_and_new_and_keeps_uuid(pool):
    async with pool.acquire() as conn:
        robin = await _human(conn, "admin", admin=True)
        old_email = await conn.fetchval("SELECT email FROM users WHERE id=$1::uuid", robin)
        assert await rename_user(conn, user_id=robin, name="Robin", email="robin@x.test",
                                 changed_by=robin) is True
        assert await rename_user(conn, user_id=robin, name="Robin", email="robin@x.test",
                                 changed_by=robin) is False
        ev = await _events(conn, robin, "user_renamed")
    import json
    det = json.loads(ev[0]["detail"]) if isinstance(ev[0]["detail"], str) else ev[0]["detail"]
    assert det == {"old": {"name": "admin", "email": old_email},
                   "new": {"name": "Robin", "email": "robin@x.test"}}


@pytest.mark.asyncio
async def test_rename_refuses_taken_email_and_ignores_agent_email(pool):
    async with pool.acquire() as conn:
        a = await _human(conn)
        b = await _human(conn)
        b_email = await conn.fetchval("SELECT email FROM users WHERE id=$1::uuid", b)
        with pytest.raises(PrincipalChangeRefused) as exc:
            await rename_user(conn, user_id=a, name="A", email=b_email.upper(), changed_by=a)
        assert exc.value.code == "email_taken"
        aid, _ = await create_agent(conn, owner_id=a, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
        before = await conn.fetchval("SELECT email FROM users WHERE id=$1::uuid", aid)
        await rename_user(conn, user_id=aid, name="bot2", email="x@y.test", changed_by=a)
        row = await conn.fetchrow("SELECT name, email FROM users WHERE id=$1::uuid", aid)
    assert (row["name"], row["email"]) == ("bot2", before)


# ---- ceiling --------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_ceiling_for_people_only_and_never_on_admins(pool):
    async with pool.acquire() as conn:
        robin = await _human(conn, admin=True)
        alice = await _human(conn)
        aid, _ = await create_agent(conn, owner_id=alice, name="bot", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
        assert await set_ceiling(conn, user_id=alice, permission="read", contexts=["dev"],
                                 kinds=None, changed_by=robin) is True
        with pytest.raises(PrincipalChangeRefused, match="Admins"):
            await set_ceiling(conn, user_id=robin, permission="read", contexts=None,
                              kinds=None, changed_by=robin)
        with pytest.raises(PrincipalChangeRefused) as exc:
            await set_ceiling(conn, user_id=aid, permission="read", contexts=None,
                              kinds=None, changed_by=robin)
        assert exc.value.code == "not_human"
        # promotion of a person with a ceiling is refused (would lose the web)
        with pytest.raises(RoleChangeRefused) as rexc:
            await set_role(conn, user_id=alice, make_admin=True, changed_by=robin)
        assert rexc.value.code == "ceiling_set"
        # clearing works and is logged; the agent follows the owner at once
        await set_ceiling(conn, user_id=alice, permission=None, contexts=None,
                          kinds=None, changed_by=robin)
        ev = await _events(conn, alice, "ceiling_changed")
    assert len(ev) == 2


# ---- owner change (E4, G9) ------------------------------------------------- #

@pytest.mark.asyncio
async def test_owner_change_only_to_active_people_with_history(pool):
    async with pool.acquire() as conn:
        robin = await _human(conn, "Robin", admin=True)
        alice = await _human(conn, "Alice")
        gone = await _human(conn, "Gone")
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", gone)
        aid, plain = await create_agent(conn, owner_id=alice, name="bot",
                                        permission="write", contexts=None, kinds=None,
                                        expires_at=None)
        other, _ = await create_agent(conn, owner_id=alice, name="bot2",
                                      permission="read", contexts=None, kinds=None,
                                      expires_at=None)
        for target in (gone, other):
            with pytest.raises(PrincipalChangeRefused):
                await set_owner(conn, agent_id=aid, new_owner_id=target, changed_by=robin)
        with pytest.raises(PrincipalChangeRefused):
            await set_owner(conn, agent_id=alice, new_owner_id=robin, changed_by=robin)
        assert await set_owner(conn, agent_id=aid, new_owner_id=robin, changed_by=robin)
        assert not await set_owner(conn, agent_id=aid, new_owner_id=robin, changed_by=robin)
        # the agent keeps working under its new owner
        assert (await resolve_scope_from_token(conn, plain)).actor_id == aid
        hist = await owner_history(conn, aid)
    assert [(h["what"], h["old"], h["new"], h["by"]) for h in hist] == [
        ("owner_changed", "Alice", "Robin", "Robin"),
        ("agent_created", None, "Alice", "Alice"),
    ]


# ---- display + retention ----------------------------------------------------- #

@pytest.mark.asyncio
async def test_agents_display_with_owner(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn, "Alice")
        aid, _ = await create_agent(conn, owner_id=alice, name="laptop", permission="read",
                                    contexts=None, kinds=None, expires_at=None)
        names = await user_names(conn)
    assert names[aid] == "laptop (Alice)" and names[alice] == "Alice"


@pytest.mark.asyncio
async def test_retention_keeps_rights_changes_forever(pool):
    async with pool.acquire() as conn:
        uid = await _human(conn)
        for etype, age in (("login_success", 400), ("login_success", 10),
                           ("role_changed", 400), ("owner_changed", 900),
                           ("user_renamed", 800), ("ceiling_changed", 500)):
            await conn.execute(
                "INSERT INTO auth_events (event_type, user_id, created_at) "
                "VALUES ($1, $2::uuid, now() - make_interval(days => $3))", etype, uid, age)
        deleted = await auth_events.prune(conn)
        left = sorted(r["event_type"] for r in await conn.fetch(
            "SELECT event_type FROM auth_events WHERE user_id=$1::uuid", uid))
    assert deleted >= 1
    assert left == ["ceiling_changed", "login_success", "owner_changed", "role_changed",
                    "user_renamed"]
