"""CORS for browser-based MCP/OAuth clients (wave 1 #8 — v1 src/auth/cors.ts).

Pure ASGI middleware over the MCP + OAuth surfaces (/mcp, /oauth, /.well-known
— the paths a browser MCP client like claude.ai actually hits): claude.ai and
claude.com get the MCP headers and a 204 preflight; every other origin is
simply not echoed (the request still runs — bearer/PKCE auth is the actual
gate). Deliberately NOT Starlette's CORSMiddleware: the MCP transport streams
(SSE), and a pure ASGI pass-through cannot interfere with that. Strict
allowlist, never '*' — these endpoints accept credentialed writes.

The Origin header is matched against an exact set (no sub-domain prefixing,
no protocol-relative or null tricks), and only ever echoed verbatim from that
set — never reflected from arbitrary input.
"""
from __future__ import annotations

ALLOWED_ORIGINS = {"https://claude.ai", "https://claude.com"}
_PREFIXES = ("/mcp", "/oauth", "/.well-known")
_ALLOW_METHODS = b"GET, POST, OPTIONS"
_ALLOW_HEADERS = (b"Authorization, Content-Type, Accept, "
                  b"Mcp-Session-Id, Mcp-Protocol-Version")
_EXPOSE_HEADERS = b"Mcp-Session-Id, Mcp-Protocol-Version, WWW-Authenticate"
_MAX_AGE = b"86400"


class McpCorsMiddleware:
    def __init__(self, app, path_prefixes: tuple[str, ...] = _PREFIXES):
        self.app = app
        self.prefixes = path_prefixes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(self.prefixes):
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        origin = headers.get("origin")
        # Exact-set membership only — a value like https://claude.ai.evil.com
        # or a protocol-relative //claude.ai never matches.
        allowed = origin in ALLOWED_ORIGINS

        if scope["method"] == "OPTIONS":
            # v1 parity: OPTIONS always short-circuits with 204; the CORS grant
            # is attached only for an allowed origin.
            out = [(b"vary", b"Origin")]
            if allowed:
                out += [
                    (b"access-control-allow-origin", origin.encode("latin-1")),
                    (b"access-control-allow-methods", _ALLOW_METHODS),
                    (b"access-control-allow-headers", _ALLOW_HEADERS),
                    (b"access-control-expose-headers", _EXPOSE_HEADERS),
                    (b"access-control-max-age", _MAX_AGE),
                ]
            await send({"type": "http.response.start", "status": 204,
                        "headers": out})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_cors(message):
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                hdrs.append((b"vary", b"Origin"))
                if allowed:
                    hdrs.extend([
                        (b"access-control-allow-origin",
                         origin.encode("latin-1")),
                        (b"access-control-expose-headers", _EXPOSE_HEADERS),
                    ])
                message = {**message, "headers": hdrs}
            await send(message)

        await self.app(scope, receive, send_with_cors)
