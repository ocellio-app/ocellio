"""RFC 9728 / MCP-Authorization 401 challenge for the /mcp resource.

Spec-compliant MCP clients (claude.ai, Claude Desktop, Claude Code) bootstrap
OAuth by hitting the MCP endpoint WITHOUT a token and reading the
``WWW-Authenticate`` challenge, which points at the protected-resource metadata
(``/.well-known/oauth-protected-resource``). From there they discover the auth
server, do Dynamic Client Registration, and run the authorization-code flow.

The FastMCP streamable app does per-tool bearer auth and would otherwise let an
unauthenticated connect through with no challenge, so OAuth discovery never
starts (claude.ai reports "registration with the auth service failed").

This ASGI wrapper short-circuits any /mcp HTTP request lacking an Authorization
Bearer header with ``401`` + the challenge. Requests that DO carry a Bearer
header pass through unchanged — token validity is still checked per-tool, so a
garbage token yields the same in-band auth error as before.

``on_reject`` (a48) runs after the 401 has been sent; mcp.guard uses it to log
the missing bearer as a failed sign-in without delaying the answer.
"""
from __future__ import annotations

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"


def _origin(scope) -> str:
    headers = dict(scope.get("headers") or [])
    host = (headers.get(b"host", b"") or b"").decode() or "localhost"
    proto = (headers.get(b"x-forwarded-proto", b"") or b"").decode() or scope.get("scheme", "http")
    return f"{proto}://{host}"


class MCPAuthChallenge:
    """Wrap an ASGI app so unauthenticated HTTP requests receive a 401 + a
    ``WWW-Authenticate: Bearer resource_metadata="<origin>/.well-known/oauth-protected-resource"``
    challenge (RFC 9728). Non-HTTP scopes (lifespan, websocket) pass through."""

    def __init__(self, app, on_reject=None):
        self.app = app
        self.on_reject = on_reject  # async (scope) -> None, after the 401

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            headers = dict(scope.get("headers") or [])
            authz = headers.get(b"authorization", b"") or b""
            if not authz.lower().startswith(b"bearer "):
                prm = _origin(scope) + PROTECTED_RESOURCE_PATH
                challenge = f'Bearer resource_metadata="{prm}"'.encode()
                body = b'{"error":"unauthorized","error_description":"Bearer token required"}'
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", challenge),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                if self.on_reject is not None:
                    await self.on_reject(scope)
                return
        await self.app(scope, receive, send)
