"""/mcp without trailing slash: no 307, same endpoint as /mcp/ (a66)."""
import httpx
import pytest
from httpx import ASGITransport
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from ocellio.mcp.slash import McpSlashMiddleware


async def _run(app, scope):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        sent.append(m)

    await app(scope, receive, send)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("path,expected", [
    ("/mcp", "/mcp/"),
    ("/mcp/", "/mcp/"),
    ("/mcpx", "/mcpx"),
    ("/mcp/foo", "/mcp/foo"),
    ("/health", "/health"),
])
async def test_rewrites_only_bare_mcp(path, expected):
    seen = []

    async def inner(scope, receive, send):
        seen.append((scope["path"], scope.get("raw_path"), scope.get("query_string")))

    scope = {"type": "http", "path": path, "raw_path": path.encode(), "query_string": b"a=1"}
    await _run(McpSlashMiddleware(inner), scope)
    assert seen[0][0] == expected
    assert seen[0][1] == expected.encode()
    assert seen[0][2] == b"a=1"


@pytest.mark.asyncio
async def test_non_http_scope_untouched():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope)

    scope = {"type": "lifespan"}
    await McpSlashMiddleware(inner)(scope, None, None)
    assert seen == [scope]


def _stub_mcp():
    async def endpoint(request):
        return PlainTextResponse(f"mcp {request.method}")
    return Starlette(routes=[Route("/", endpoint, methods=["GET", "POST"])])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
async def test_create_app_serves_bare_mcp_without_redirect(path):
    from ocellio.api import create_app
    app = create_app()
    app.mount("/mcp", _stub_mcp())
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        resp = await client.post(path, follow_redirects=False)
    assert resp.status_code == 200, (resp.status_code, resp.headers.get("location"))
    assert resp.text == "mcp POST"
