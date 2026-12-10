"""HTTP-level parity wave 1 — /ping, MCP CORS allowlist, OAuth rate limits."""
import pytest
CF_EDGE = "162.158.0.10"   # inside Cloudflare's 162.158.0.0/15 (client_ip)


@pytest.fixture(autouse=True)
def _reset_oauth_rate_limiters():
    """Deterministic 429 tests — clear the in-process windows between tests."""
    from ocellio.auth import oauth_routes
    for limiter in (oauth_routes._REGISTER_LIMIT, oauth_routes._TOKEN_LIMIT,
                    oauth_routes._AUTHORIZE_LIMIT):
        limiter._hits.clear()
    yield
    for limiter in (oauth_routes._REGISTER_LIMIT, oauth_routes._TOKEN_LIMIT,
                    oauth_routes._AUTHORIZE_LIMIT):
        limiter._hits.clear()


@pytest.mark.asyncio
async def test_ping_is_public_plaintext_pong(client_factory):
    async with client_factory() as c:
        r = await c.get("/ping")
    assert r.status_code == 200
    assert r.text == "pong"
    assert r.headers["content-type"].startswith("text/plain")


@pytest.mark.asyncio
async def test_mcp_cors_preflight_for_claude_ai(client_factory):
    async with client_factory() as c:
        r = await c.options("/mcp", headers={
            "Origin": "https://claude.ai",
            "Access-Control-Request-Method": "POST",
        })
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "https://claude.ai"
    assert "POST" in r.headers["access-control-allow-methods"]
    assert "Authorization" in r.headers["access-control-allow-headers"]
    assert "Mcp-Session-Id" in r.headers["access-control-allow-headers"]
    assert "Mcp-Session-Id" in r.headers["access-control-expose-headers"]
    assert r.headers["access-control-max-age"] == "86400"
    assert "Origin" in r.headers.get("vary", "")


@pytest.mark.asyncio
async def test_mcp_cors_actual_request_echoes_allowed_origin(client_factory):
    async with client_factory() as c:
        r = await c.post("/mcp", headers={"Origin": "https://claude.com"})
    # whatever the MCP layer answers, the CORS headers must be present
    assert r.headers.get("access-control-allow-origin") == "https://claude.com"
    assert "Origin" in r.headers.get("vary", "")


@pytest.mark.asyncio
async def test_mcp_cors_disallowed_origin_not_echoed(client_factory):
    async with client_factory() as c:
        r = await c.options("/mcp", headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        })
        r_post = await c.post("/mcp", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    assert "access-control-allow-origin" not in r_post.headers


@pytest.mark.asyncio
async def test_cors_does_not_touch_non_mcp_routes(client_factory):
    async with client_factory() as c:
        r = await c.get("/health", headers={"Origin": "https://claude.ai"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.asyncio
async def test_oauth_register_rate_limited(client_factory):
    async with client_factory() as c:
        codes = []
        for _ in range(11):
            r = await c.post("/oauth/register", json={
                "client_name": "t", "redirect_uris": ["https://x.example/cb"]})
            codes.append(r.status_code)
    assert all(code != 429 for code in codes[:10])
    assert codes[10] == 429
    assert r.json() == {"error": "too_many_requests"}


@pytest.mark.asyncio
async def test_oauth_token_rate_limited(client_factory):
    async with client_factory() as c:
        last = None
        for i in range(61):
            last = await c.post("/oauth/token", data={"grant_type": "authorization_code"})
            if i < 60:
                assert last.status_code != 429, f"hit limit early at {i}"
    assert last.status_code == 429
    assert last.json() == {"error": "too_many_requests"}


@pytest.mark.asyncio
async def test_cors_covers_oauth_and_well_known(client_factory):
    async with client_factory() as c:
        r_oauth = await c.options("/oauth/token", headers={
            "Origin": "https://claude.ai",
            "Access-Control-Request-Method": "POST"})
        r_wk = await c.options("/.well-known/oauth-authorization-server", headers={
            "Origin": "https://claude.ai",
            "Access-Control-Request-Method": "GET"})
    assert r_oauth.status_code == 204
    assert r_oauth.headers["access-control-allow-origin"] == "https://claude.ai"
    assert r_wk.headers["access-control-allow-origin"] == "https://claude.ai"


@pytest.mark.asyncio
async def test_oauth_limiter_uses_cf_connecting_ip(client_factory):
    """A rotating X-Forwarded-For must NOT mint fresh limiter keys; the trusted
    CF-Connecting-IP is the key, so the same client still gets throttled."""
    async with client_factory(peer=CF_EDGE) as c:   # request came through Cloudflare
        codes = []
        for i in range(11):
            r = await c.post("/oauth/register",
                             headers={"CF-Connecting-IP": "9.9.9.9",
                                      "X-Forwarded-For": f"1.2.3.{i}"},
                             json={"client_name": "t",
                                   "redirect_uris": ["https://x.example/cb"]})
            codes.append(r.status_code)
    assert codes[10] == 429                              # rotating XFF did not help
