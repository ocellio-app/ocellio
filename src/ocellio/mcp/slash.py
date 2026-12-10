"""Serve ``/mcp`` without the trailing-slash redirect (Phase-1 bugfix, a66).

The MCP app is mounted at ``/mcp`` with ``streamable_http_path="/"``, so its
real endpoint is ``/mcp/``. Starlette answers a request for ``/mcp`` with a
307 to ``/mcp/``. Clients that do not follow redirects on POST (or drop the
Authorization header when they do) then fail, although ``/mcp`` is the URL we
document and advertise as the OAuth resource.

This pure ASGI middleware rewrites the exact path ``/mcp`` to ``/mcp/`` before
routing, so both spellings reach the same endpoint with no redirect. Nothing
else is touched: other paths, query strings and non-HTTP scopes pass as is.
"""

_BARE = "/mcp"
_SLASHED = "/mcp/"


class McpSlashMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == _BARE:
            scope = dict(scope, path=_SLASHED, raw_path=_SLASHED.encode())
        await self.app(scope, receive, send)
