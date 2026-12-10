import pytest

from ocellio.auth.auth_events import emit
from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_auth_audit_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/audit/auth")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_auth_audit_forbidden_for_non_admin(client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=False)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/audit/auth")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_auth_audit_renders_events(pool, client_factory, seed_user, mint_session):
    await emit(pool, event_type="login_failure", actor="public", outcome="failure",
               detail={"reason": "verify_failed"})
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True))}) as c:
        r = await c.get("/audit/auth")
    assert r.status_code == 200
    assert "login_failure" in r.text and "verify_failed" in r.text
    assert 'style="' not in r.text and "Content-Security-Policy" in r.headers


@pytest.mark.asyncio
async def test_auth_audit_outcome_filter(pool, client_factory, seed_user, mint_session):
    await emit(pool, event_type="login_success", actor="x")
    await emit(pool, event_type="login_failure", actor="public", outcome="failure")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True))}) as c:
        r = await c.get("/audit/auth?outcome=failure")
    assert "<code>login_failure</code>" in r.text
    assert "<code>login_success</code>" not in r.text


@pytest.mark.asyncio
async def test_nav_auth_log_link_admin_only(client_factory, seed_user, mint_session):
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True))}) as c:
        admin_nav = (await c.get("/settings")).text
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=False))}) as c:
        user_nav = (await c.get("/settings")).text
    # Decision 06b17bf7 + Menu A: the settings sidebar reaches both logs through
    # Workspace → Logs, only for admins.
    assert 'href="/settings/logs"' in admin_nav
    assert 'href="/settings/logs"' not in user_nav


@pytest.mark.asyncio
async def test_auth_audit_shows_mcp_failures_next_to_older_rows(
        pool, client_factory, seed_user, mint_session):
    """a48 (06aca122 AK 3): the new MCP failure rows use the existing columns,
    so older rows and the new ones render side by side and filter alike."""
    await emit(pool, event_type="login_failure", actor="public", outcome="failure")
    await emit(pool, event_type="mcp_request", actor="public", ip="203.0.113.7",
               source="mcp", outcome="failure",
               detail={"reason": "invalid_or_expired_token"})
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        page = await c.get("/audit/auth?outcome=failure")
    assert page.status_code == 200
    assert "<code>login_failure</code>" in page.text
    assert "<code>mcp_request</code>" in page.text
    assert "reason=invalid_or_expired_token" in page.text
    assert "203.0.113.7" in page.text
