import pytest

from ocellio.mcp.challenge import MCPAuthChallenge


async def _drive(app, scope):
    sent = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await app(scope, receive, send)
    return sent


@pytest.mark.asyncio
async def test_no_token_returns_401_with_challenge():
    called = []

    async def inner(scope, receive, send):
        called.append(1)

    app = MCPAuthChallenge(inner)
    scope = {"type": "http",
             "headers": [(b"host", b"ocellio.example.org"), (b"x-forwarded-proto", b"https")]}
    sent = await _drive(app, scope)
    assert sent[0]["status"] == 401
    hdrs = dict(sent[0]["headers"])
    assert hdrs[b"www-authenticate"] == (
        b'Bearer resource_metadata="https://ocellio.example.org/.well-known/oauth-protected-resource"')
    assert not called  # short-circuited before the inner app


@pytest.mark.asyncio
async def test_bearer_token_passes_through():
    called = []

    async def inner(scope, receive, send):
        called.append(1)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = MCPAuthChallenge(inner)
    scope = {"type": "http", "headers": [(b"authorization", b"Bearer pt_x"), (b"host", b"h")]}
    sent = await _drive(app, scope)
    assert called and sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_non_http_scope_passes_through():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])

    await MCPAuthChallenge(inner)({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]
