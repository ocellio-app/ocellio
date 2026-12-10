"""AO4 — OAuth "act as agent" (ADR-AO 06aef45b §3.6, task 06aef496-3a46)."""
from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI

from ocellio.auth.agents import create_agent
from ocellio.auth.effective import EffectiveDenied
from ocellio.auth.oauth import register_client
from ocellio.auth.oauth_grants import list_granted_clients_for_user, revoke_client_for_user
from ocellio.auth.oauth_routes import get_pool as oauth_get_pool
from ocellio.auth.oauth_routes import router as oauth_router
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.tokens import _base62_body, hash_token
from ocellio.auth.users import create_user, deactivate_user

BASE_URL = "http://testserver"
MCP_RESOURCE = f"{BASE_URL}/mcp"
_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
_CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
_REDIRECT = "https://claude.ai/api/mcp/auth_callback"  # a known host (AUTH-04)


def _app(pool) -> FastAPI:
    app = FastAPI()
    app.include_router(oauth_router)
    app.dependency_overrides[oauth_get_pool] = lambda: pool
    return app


async def _call(app, method, path, **kw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url=BASE_URL, follow_redirects=False) as c:
        return await c.request(method, path, **kw)


async def _session(pool, user_id: str) -> str:
    st = f"st_{_base62_body(32)}"
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO user_sessions (user_id, token_hash) "
                           "VALUES ($1::uuid, $2)", user_id, hash_token(st))
    return st


async def _setup(pool, *, permission="read", contexts=None):
    async with pool.acquire() as conn:
        human = await create_user(conn, name="Owner", is_admin=False)
        agent_id, _ = await create_agent(conn, owner_id=human["id"], name="bot-x",
                                         permission=permission, contexts=contexts,
                                         kinds=None, expires_at=None)
        client = await register_client(conn, client_name="claude.ai",
                                       redirect_uris=[_REDIRECT])
    return human, agent_id, client


async def _authorize(app, pool, human, client, act_as="", expect=302):
    st = await _session(pool, human["id"])
    csrf = secrets.token_urlsafe(16)
    r = await _call(app, "POST", "/oauth/authorize",
                    cookies={"ocellio_session": st, "ocellio_csrf": csrf},
                    data={"action": "allow", "client_id": client["client_id"],
                          "redirect_uri": _REDIRECT, "code_challenge": _CHALLENGE,
                          "code_challenge_method": "S256", "resource": MCP_RESOURCE,
                          "csrf_token": csrf, "act_as": act_as})
    assert r.status_code == expect, (r.status_code, r.text)
    if expect != 302:
        return r
    return parse_qs(urlparse(r.headers["location"]).query)["code"][0]


async def _exchange(app, client, code):
    r = await _call(app, "POST", "/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": _REDIRECT,
        "code_verifier": _VERIFIER, "client_id": client["client_id"],
        "resource": MCP_RESOURCE})
    return r


async def _refresh(app, client, rt):
    return await _call(app, "POST", "/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": rt,
        "client_id": client["client_id"], "resource": MCP_RESOURCE})


@pytest.mark.asyncio
async def test_consent_page_offers_own_agents(pool):
    human, agent_id, client = await _setup(pool)
    st = await _session(pool, human["id"])
    r = await _call(_app(pool), "GET", "/oauth/authorize", cookies={"ocellio_session": st},
                    params={"response_type": "code", "client_id": client["client_id"],
                            "redirect_uri": _REDIRECT, "code_challenge": _CHALLENGE,
                            "code_challenge_method": "S256", "resource": MCP_RESOURCE})
    assert r.status_code == 200
    assert 'name="act_as" value=""' in r.text
    assert f'value="{agent_id}"' in r.text and "bot-x" in r.text


@pytest.mark.asyncio
async def test_consent_page_without_agents_has_no_choice(pool):
    async with pool.acquire() as conn:
        human = await create_user(conn, name="Solo", is_admin=False)
        client = await register_client(conn, client_name="c", redirect_uris=[_REDIRECT])
    st = await _session(pool, human["id"])
    r = await _call(_app(pool), "GET", "/oauth/authorize", cookies={"ocellio_session": st},
                    params={"response_type": "code", "client_id": client["client_id"],
                            "redirect_uri": _REDIRECT, "code_challenge": _CHALLENGE,
                            "code_challenge_method": "S256", "resource": MCP_RESOURCE})
    assert r.status_code == 200 and "act_as" not in r.text


@pytest.mark.asyncio
async def test_act_as_agent_binds_tokens_to_agent(pool):
    human, agent_id, client = await _setup(pool, permission="read", contexts=["dev"])
    app = _app(pool)
    code = await _authorize(app, pool, human, client, act_as=agent_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT user_id::text, granted_by::text, scope_permission, "
                                  "scope_contexts FROM oauth_auth_codes "
                                  "WHERE code_hash = $1", hash_token(code))
    assert (row["user_id"], row["granted_by"]) == (agent_id, human["id"])
    assert row["scope_permission"] == "read" and list(row["scope_contexts"]) == ["dev"]

    r = await _exchange(app, client, code)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"] == "read"
    async with pool.acquire() as conn:
        for tbl, tok in (("oauth_access_tokens", body["access_token"]),
                         ("oauth_refresh_tokens", body["refresh_token"])):
            t = await conn.fetchrow(f"SELECT user_id::text, granted_by::text FROM {tbl} "
                                    "WHERE token_hash = $1", hash_token(tok))
            assert (t["user_id"], t["granted_by"]) == (agent_id, human["id"]), tbl
        auth = await resolve_scope_from_token(conn, body["access_token"])
    # ping returns actor_id from this AuthContext
    assert auth.actor_id == agent_id and auth.principal_type == "agent"
    assert auth.scope.permission == "read" and auth.scope.contexts == ["dev"]

    r2 = await _refresh(app, client, body["refresh_token"])
    assert r2.status_code == 200, r2.text
    async with pool.acquire() as conn:
        t = await conn.fetchrow("SELECT user_id::text, granted_by::text FROM "
                                "oauth_access_tokens WHERE token_hash = $1",
                                hash_token(r2.json()["access_token"]))
    assert (t["user_id"], t["granted_by"]) == (agent_id, human["id"])


@pytest.mark.asyncio
async def test_act_as_me_is_unchanged(pool):
    human, _, client = await _setup(pool)
    app = _app(pool)
    body = (await _exchange(app, client, await _authorize(app, pool, human, client))).json()
    assert body["scope"] == "write"
    async with pool.acquire() as conn:
        t = await conn.fetchrow("SELECT user_id::text, granted_by FROM oauth_access_tokens "
                                "WHERE token_hash = $1", hash_token(body["access_token"]))
    assert t["user_id"] == human["id"] and t["granted_by"] is None


@pytest.mark.asyncio
async def test_foreign_or_inactive_agent_is_refused(pool):
    human, agent_id, client = await _setup(pool)
    async with pool.acquire() as conn:
        other = await create_user(conn, name="Other", is_admin=False)
    app = _app(pool)
    r = await _authorize(app, pool, other, client, act_as=agent_id, expect=400)
    assert "invalid_agent" in r.text
    r = await _authorize(app, pool, human, client, act_as="not-a-uuid", expect=400)
    assert "invalid_agent" in r.text
    async with pool.acquire() as conn:
        await deactivate_user(conn, agent_id)
    await _authorize(app, pool, human, client, act_as=agent_id, expect=400)


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["agent", "owner"])
async def test_deactivation_invalidates_access_and_refresh(pool, who):
    human, agent_id, client = await _setup(pool, permission="write")
    app = _app(pool)
    body = (await _exchange(app, client,
                            await _authorize(app, pool, human, client, act_as=agent_id))).json()
    async with pool.acquire() as conn:
        await deactivate_user(conn, agent_id if who == "agent" else human["id"])
        if who == "agent":
            assert await resolve_scope_from_token(conn, body["access_token"]) is None
        else:
            with pytest.raises(EffectiveDenied):
                await resolve_scope_from_token(conn, body["access_token"])
    r = await _refresh(app, client, body["refresh_token"])
    assert r.status_code == 400 and "invalid_grant" in r.text


@pytest.mark.asyncio
async def test_code_exchange_refused_after_owner_deactivated(pool):
    human, agent_id, client = await _setup(pool)
    app = _app(pool)
    code = await _authorize(app, pool, human, client, act_as=agent_id)
    async with pool.acquire() as conn:
        await deactivate_user(conn, human["id"])
    r = await _exchange(app, client, code)
    assert r.status_code == 400 and "invalid_grant" in r.text


@pytest.mark.asyncio
async def test_owner_sees_and_revokes_agent_grant_separately(pool):
    human, agent_id, client = await _setup(pool, permission="write")
    app = _app(pool)
    mine = (await _exchange(app, client, await _authorize(app, pool, human, client))).json()
    theirs = (await _exchange(app, client,
                              await _authorize(app, pool, human, client, act_as=agent_id))).json()
    async with pool.acquire() as conn:
        rows = await list_granted_clients_for_user(conn, human["id"])
        assert {(r["principal_id"], r["as_agent"]) for r in rows} == {
            (human["id"], False), (agent_id, True)}
        assert {r["principal_name"] for r in rows if r["as_agent"]} == {"bot-x"}
        # someone else cannot revoke the agent grant
        other = await create_user(conn, name="Other", is_admin=False)
        assert await revoke_client_for_user(conn, client["id"], other["id"], agent_id) == 0
        assert await revoke_client_for_user(conn, client["id"], human["id"], agent_id) == 2  # access + refresh (AUTH-03)
        assert await resolve_scope_from_token(conn, theirs["access_token"]) is None
        assert (await resolve_scope_from_token(conn, mine["access_token"])).actor_id == human["id"]
