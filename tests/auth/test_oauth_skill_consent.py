"""Consent tick "Also allow changing skills" (AUTH-04 part 2, task 06ad32b9-2069).

Only an admin sees the tick (only an admin user writes skills at all). The
choice travels from the code to the access and refresh token and survives a
refresh; default is off. tests/mcp/test_oauth_skill_gate.py covers the gate.
"""
from __future__ import annotations

import secrets
from urllib.parse import parse_qs, urlparse

import pytest

from ocellio.auth.oauth import register_client
from ocellio.auth.users import create_user

from .test_oauth_routes import (
    _CHALLENGE, _VERIFIER, MCP_RESOURCE, _get, _inject_session, _make_app, _post,
)

REDIRECT = "https://claude.ai/api/mcp/auth_callback"


async def _setup(pool, *, admin: bool):
    app = _make_app(pool)
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Skill Consent", is_admin=admin)
        client = await register_client(conn, client_name="claude.ai", redirect_uris=[REDIRECT])
    return app, client, await _inject_session(pool, user["id"])


async def _consent_html(pool, *, admin: bool) -> str:
    app, client, session = await _setup(pool, admin=admin)
    r = await _get(app, "/oauth/authorize", cookies={"ocellio_session": session}, params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": _CHALLENGE, "code_challenge_method": "S256",
        "resource": MCP_RESOURCE})
    assert r.status_code == 200
    return r.text


async def _grant(pool, **extra):
    """Consent as an admin, exchange the code, refresh once. Returns the
    skill_writes of code, first token pair and refreshed pair."""
    app, client, session = await _setup(pool, admin=True)
    csrf = secrets.token_urlsafe(16)
    r = await _post(app, "/oauth/authorize",
                    cookies={"ocellio_session": session, "ocellio_csrf": csrf},
                    data={"action": "allow", "client_id": client["client_id"],
                          "redirect_uri": REDIRECT, "code_challenge": _CHALLENGE,
                          "code_challenge_method": "S256", "resource": MCP_RESOURCE,
                          "csrf_token": csrf, **extra})
    assert r.status_code == 302
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    tok = await _post(app, "/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "code_verifier": _VERIFIER, "client_id": client["client_id"],
        "resource": MCP_RESOURCE})
    assert tok.status_code == 200, tok.text
    ref = await _post(app, "/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": tok.json()["refresh_token"],
        "client_id": client["client_id"], "resource": MCP_RESOURCE})
    assert ref.status_code == 200, ref.text
    async with pool.acquire() as conn:
        cid = str(client["id"])
        codes = [r["skill_writes"] for r in await conn.fetch(
            "SELECT skill_writes FROM oauth_auth_codes WHERE client_id = $1::uuid", cid)]
        access = [r["skill_writes"] for r in await conn.fetch(
            "SELECT skill_writes FROM oauth_access_tokens WHERE client_id = $1::uuid "
            "ORDER BY created_at", cid)]
        refresh = [r["skill_writes"] for r in await conn.fetch(
            "SELECT skill_writes FROM oauth_refresh_tokens WHERE client_id = $1::uuid "
            "ORDER BY created_at", cid)]
    return codes, access, refresh


@pytest.mark.asyncio
async def test_an_admin_sees_the_tick_unchecked(pool):
    html = await _consent_html(pool, admin=True)
    assert '<input type="checkbox" name="allow_skills" value="1">' in html
    assert "Also allow changing skills" in html


@pytest.mark.asyncio
async def test_a_non_admin_sees_no_tick(pool):
    assert "allow_skills" not in await _consent_html(pool, admin=False)


@pytest.mark.asyncio
async def test_the_tick_travels_through_code_tokens_and_refresh(pool):
    codes, access, refresh = await _grant(pool, allow_skills="1")
    assert codes == [True] and access == [True, True] and refresh == [True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"allow_skills": ""}, {"allow_skills": "yes"}])
async def test_without_the_tick_nothing_carries_skill_writes(pool, extra):
    codes, access, refresh = await _grant(pool, **extra)
    assert codes == [False] and access == [False, False] and refresh == [False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("tick", [True, False])
async def test_the_connections_list_shows_the_skill_right(pool, tick):
    from ocellio.auth.oauth import create_access_token
    from ocellio.auth.oauth_grants import list_granted_clients_for_user
    from ocellio.auth.scope import Scope
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Lister", is_admin=True)
        client = await register_client(conn, client_name="c", redirect_uris=[REDIRECT])
        await create_access_token(conn, client_id=str(client["id"]), user_id=str(user["id"]),
                                  scope=Scope(permission="write"), resource=MCP_RESOURCE,
                                  skill_writes=tick)
        rows = await list_granted_clients_for_user(conn, str(user["id"]))
    assert [r["skill_writes"] for r in rows] == [tick]
