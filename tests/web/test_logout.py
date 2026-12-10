import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_logout_form_csrf_revokes_and_clears(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "tk"}) as c:
        r = await c.post("/logout", data={"csrf_token": "tk"})
    assert r.status_code in (302, 303)
    async with pool.acquire() as conn:
        revoked = await conn.fetchval("SELECT revoked_at FROM user_sessions")
    assert revoked is not None
    set_cookie = r.headers.get("set-cookie", "")
    assert "ocellio_session=" in set_cookie and "Max-Age=0" in set_cookie


@pytest.mark.asyncio
async def test_logout_rejects_bad_csrf(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "tk"}) as c:
        r = await c.post("/logout", data={"csrf_token": "wrong"})
    assert r.status_code == 403
