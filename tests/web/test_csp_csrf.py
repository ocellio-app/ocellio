import uuid

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.security import CSP


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/login", "/pulse", "/projects", "/entities", "/graph", "/shares"])
async def test_every_html_route_carries_csp(client_factory, seed_user, mint_session, path):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert r.headers["content-security-policy"] == CSP
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_revoke_share_requires_csrf(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.post(f"/shares/{uuid.uuid4()}/revoke", data={"csrf_token": "x"})
    assert r.status_code == 403  # no matching ocellio_csrf cookie
