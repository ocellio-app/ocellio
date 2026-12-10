"""AO1 (ADR-AO E5): a human's role can change — with invariants and audit."""
import json
import uuid

import pytest

from ocellio.auth.bootstrap import ADMIN_LOGIN_LABEL
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.roles import RoleChangeRefused, set_role
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user


async def _user(conn, *, admin=False) -> str:
    u = await create_user(conn, name="U", is_admin=admin,
                          email=f"u{uuid.uuid4().hex}@x.test")
    return u["id"]


async def _is_admin(conn, uid) -> bool:
    return await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", uid)


@pytest.mark.asyncio
async def test_promote_and_demote_with_audit(pool):
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        alice = await _user(conn)
        assert await set_role(conn, user_id=alice, make_admin=True, changed_by=boss)
        assert await _is_admin(conn, alice) is True
        assert await set_role(conn, user_id=alice, make_admin=False, changed_by=boss)
        assert await _is_admin(conn, alice) is False
        rows = await conn.fetch(
            "SELECT actor, detail FROM auth_events WHERE event_type='role_changed' "
            "AND user_id=$1::uuid ORDER BY seq", alice)
    assert [(r["actor"], json.loads(r["detail"])) for r in rows] == [
        (boss, {"old": "user", "new": "admin"}),
        (boss, {"old": "admin", "new": "user"}),
    ]


@pytest.mark.asyncio
async def test_same_role_is_a_no_op_without_audit(pool):
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        alice = await _user(conn)
        assert await set_role(conn, user_id=alice, make_admin=False, changed_by=boss) is False
        n = await conn.fetchval("SELECT count(*) FROM auth_events WHERE event_type='role_changed'")
    assert n == 0


@pytest.mark.asyncio
async def test_last_active_admin_cannot_be_demoted(pool):
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        other = await _user(conn, admin=True)
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", other)
        with pytest.raises(RoleChangeRefused) as exc:
            await set_role(conn, user_id=boss, make_admin=False, changed_by=boss)
        assert exc.value.code == "last_admin"
        assert await _is_admin(conn, boss) is True


@pytest.mark.asyncio
async def test_bootstrap_admin_keeps_role(pool):
    async with pool.acquire() as conn:
        boot = await _user(conn, admin=True)
        await _user(conn, admin=True)  # another admin exists
        await create_personal_token(conn, user_id=boot, token_hash=hash_token(
            generate_personal_token()), scope=Scope(permission="admin"),
            label=ADMIN_LOGIN_LABEL)
        with pytest.raises(RoleChangeRefused) as exc:
            await set_role(conn, user_id=boot, make_admin=False, changed_by=boot)
    assert exc.value.code == "bootstrap_admin"


@pytest.mark.asyncio
async def test_agent_never_gets_a_role(pool):
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        agent = await conn.fetchval(
            "INSERT INTO users (name, email, principal_type, owner_id) "
            "VALUES ('bot', $1, 'agent', $2::uuid) RETURNING id",
            f"b{uuid.uuid4().hex}@x.test", boss)
        with pytest.raises(RoleChangeRefused) as exc:
            await set_role(conn, user_id=str(agent), make_admin=True, changed_by=boss)
    assert exc.value.code == "agent_never_admin"


@pytest.mark.asyncio
async def test_inactive_or_unknown_user_refused(pool):
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        gone = await _user(conn)
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", gone)
        with pytest.raises(RoleChangeRefused) as e1:
            await set_role(conn, user_id=gone, make_admin=True, changed_by=boss)
        with pytest.raises(RoleChangeRefused) as e2:
            await set_role(conn, user_id=str(uuid.uuid4()), make_admin=True, changed_by=boss)
    assert (e1.value.code, e2.value.code) == ("user_inactive", "user_not_found")


@pytest.mark.asyncio
async def test_demoted_users_admin_token_resolves_as_write(pool):
    """The role decides, not the stored token scope: after a demotion the
    user's admin-scoped token no longer opens admin paths."""
    async with pool.acquire() as conn:
        boss = await _user(conn, admin=True)
        alice = await _user(conn, admin=True)
        plain = generate_personal_token()
        await create_personal_token(conn, user_id=alice, token_hash=hash_token(plain),
                                    scope=Scope(permission="admin"), label="ci")
        assert (await resolve_scope_from_token(conn, plain)).scope.permission == "admin"
        await set_role(conn, user_id=alice, make_admin=False, changed_by=boss)
        auth = await resolve_scope_from_token(conn, plain)
    assert auth.scope.permission == "write"
