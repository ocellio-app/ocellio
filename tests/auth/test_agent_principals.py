"""AO2 end to end: resolver clamps, owner off ⇒ agent off, agents never get a
web session (ADR-AO 06aef45b §3.2, §3.3, E1, E4)."""
import uuid

import pytest

from ocellio.auth.effective import EffectiveDenied, may_open_web_session
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import WebSessionRefused, create_session
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user

BASE_URL = "https://testserver"


async def _human(conn, *, admin=False, **ceiling) -> str:
    u = await create_user(conn, name="H", is_admin=admin,
                          email=f"h{uuid.uuid4().hex}@x.test")
    for col, val in ceiling.items():
        await conn.execute(f"UPDATE users SET {col}=$2 WHERE id=$1::uuid", u["id"], val)
    return u["id"]


async def _agent(conn, owner: str, **ceiling) -> str:
    aid = await conn.fetchval(
        "INSERT INTO users (name, email, principal_type, owner_id) "
        "VALUES ('bot', $1, 'agent', $2::uuid) RETURNING id",
        f"b{uuid.uuid4().hex}@x.test", owner)
    for col, val in ceiling.items():
        await conn.execute(f"UPDATE users SET {col}=$2 WHERE id=$1", aid, val)
    return str(aid)


async def _token(conn, uid: str, scope: Scope) -> str:
    plain = generate_personal_token()
    await create_personal_token(conn, user_id=uid, token_hash=hash_token(plain),
                                scope=scope, label="t")
    return plain


@pytest.mark.asyncio
async def test_agent_token_resolves_capped_and_typed(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        bot = await _agent(conn, owner, ceiling_contexts=["dev"])
        # an admin-scoped row can only exist by SQL (create_personal_token
        # refuses it) — the resolver still caps it
        plain = generate_personal_token()
        await conn.execute(
            "INSERT INTO personal_tokens (user_id, token_hash, scope_permission) "
            "VALUES ($1::uuid, $2, 'admin')", bot, hash_token(plain))
        auth = await resolve_scope_from_token(conn, plain)
    assert auth.principal_type == "agent"
    assert auth.actor_id == bot
    assert auth.scope == Scope("write", contexts=["dev"])
    assert auth.opens_web_session() is False


@pytest.mark.asyncio
async def test_owner_deactivated_turns_agent_off_and_back(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        alice = await _human(conn)
        bot = await _agent(conn, alice)
        plain = await _token(conn, bot, Scope("write"))
        assert await resolve_scope_from_token(conn, plain) is not None
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", alice)
        with pytest.raises(EffectiveDenied) as exc:
            await resolve_scope_from_token(conn, plain)
        assert (exc.value.code, exc.value.status) == ("owner_inactive", 401)
        # admin re-hangs the agent to an active owner (E4) → works again
        await conn.execute("UPDATE users SET owner_id=$2::uuid WHERE id=$1::uuid", bot, owner)
        assert await resolve_scope_from_token(conn, plain) is not None


@pytest.mark.asyncio
async def test_owner_ceiling_change_applies_immediately(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn)
        bot = await _agent(conn, alice)
        plain = await _token(conn, bot, Scope("write"))
        await conn.execute(
            "UPDATE users SET ceiling_permission='read' WHERE id=$1::uuid", alice)
        auth = await resolve_scope_from_token(conn, plain)
    assert auth.scope.permission == "read"


@pytest.mark.asyncio
async def test_disjoint_limits_resolve_to_nothing(pool):
    async with pool.acquire() as conn:
        alice = await _human(conn, ceiling_contexts=["dev"])
        plain = await _token(conn, alice, Scope("write", contexts=["privat"]))
        with pytest.raises(EffectiveDenied) as exc:
            await resolve_scope_from_token(conn, plain)
        assert (exc.value.code, exc.value.status) == ("scope_empty", 403)


@pytest.mark.asyncio
async def test_admin_token_for_agent_is_refused_at_creation(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        bot = await _agent(conn, owner)
        with pytest.raises(InvalidScopeValue):
            await _token(conn, bot, Scope("admin"))
        assert await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid", bot) == 0


@pytest.mark.asyncio
async def test_admin_session_of_existing_human_admin_unchanged(pool):
    """The owner's existing account (no ceiling, admin): web session as before."""
    from ocellio.web.deps import load_auth_context
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        auth = await load_auth_context(conn, owner)
    assert auth.scope == Scope("admin") and auth.principal_type == "human"


@pytest.mark.asyncio
async def test_existing_agent_session_counts_as_logged_out(pool):
    """A session row for an agent (only possible by SQL) opens nothing —
    so OAuth consent and every web form stay closed to agents."""
    from ocellio.web.deps import RedirectToLogin, load_auth_context
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        bot = await _agent(conn, owner)
        with pytest.raises(RedirectToLogin):
            await load_auth_context(conn, bot)


@pytest.mark.asyncio
async def test_web_session_only_for_unceilinged_humans(pool):
    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        bot = await _agent(conn, owner)
        ceiled = await _human(conn, ceiling_contexts=["dev"])
        reader = await _human(conn, ceiling_permission="read")
        assert await may_open_web_session(conn, owner) is True
        assert await may_open_web_session(conn, bot) is False
        assert await may_open_web_session(conn, ceiled) is False
        assert await may_open_web_session(conn, reader) is False
        assert await may_open_web_session(conn, "not-a-uuid") is False
        with pytest.raises(WebSessionRefused):
            await create_session(conn, bot)
        assert await create_session(conn, owner)


@pytest.mark.asyncio
async def test_agent_token_login_is_refused(pool):
    """The web token login never starts a pending auth for an agent."""
    import httpx
    from httpx import ASGITransport

    from ocellio.api import create_app
    from ocellio.embed.client import StubEmbedder

    async with pool.acquire() as conn:
        owner = await _human(conn, admin=True)
        bot = await _agent(conn, owner)
        plain = await _token(conn, bot, Scope("write"))
    from ocellio.auth.csrf import CSRF_COOKIE
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL,
                                 follow_redirects=False) as c:
        await c.get("/login")  # sets the CSRF cookie
        csrf = c.cookies.get(CSRF_COOKIE)
        r = await c.post("/login", data={"csrf_token": csrf, "token": plain, "next": "/"})
    assert r.status_code in (401, 403)
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM pending_auth WHERE user_id=$1::uuid", bot) == 0
        reason = await conn.fetchval(
            "SELECT detail->>'reason' FROM auth_events WHERE user_id=$1::uuid "
            "AND event_type='login_failure' ORDER BY seq DESC LIMIT 1", bot)
    assert reason == "no_web_session"


@pytest.mark.asyncio
async def test_mcp_logs_owner_inactive_by_name(pool):
    """The failed MCP sign-in of an agent with an inactive owner is audited
    with reason owner_inactive (AO2 acceptance)."""
    from unittest.mock import MagicMock

    from ocellio.mcp.enforcement import McpAuthError
    from ocellio.mcp.server import _resolve_auth_from_ctx

    async with pool.acquire() as conn:
        alice = await _human(conn)
        bot = await _agent(conn, alice)
        plain = await _token(conn, bot, Scope("write"))
        await conn.execute("UPDATE users SET is_active=false WHERE id=$1::uuid", alice)
    req = MagicMock()
    req.headers = {"authorization": f"Bearer {plain}", "user-agent": "t"}
    req.client.host = "127.0.0.1"
    ctx = MagicMock()
    ctx.request_context.request = req
    with pytest.raises(McpAuthError, match="owner_inactive"):
        await _resolve_auth_from_ctx(ctx, pool)
    async with pool.acquire() as conn:
        reason = await conn.fetchval(
            "SELECT detail->>'reason' FROM auth_events WHERE event_type='mcp_request' "
            "AND outcome='failure' ORDER BY seq DESC LIMIT 1")
    assert reason == "owner_inactive"
