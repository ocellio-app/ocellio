"""Strict CSP + security headers for every HTML/JSON response (S4 §9).

No 'unsafe-inline': all JS lives in /static/*.js, all CSS in /static/*.css.
D3 is vendored, so script-src 'self' is sufficient and no CDN host is listed.
"""
from __future__ import annotations

from starlette.responses import Response

CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def apply_security_headers(response: Response) -> Response:
    """Attach CSP + nosniff + no-referrer to an HTML/JSON response."""
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def csp_with_form_action(response: Response, *hosts: str) -> Response:
    """Widen `form-action 'self'` on ONE already-secured response to also allow
    the given origins (the GitHub-App manifest form POSTs to github.com).
    The global CSP stays strict — only this response is widened; a response
    without the strict directive (or no hosts) is returned unchanged."""
    csp = response.headers.get("Content-Security-Policy", "")
    if hosts and "form-action 'self'" in csp:
        response.headers["Content-Security-Policy"] = csp.replace(
            "form-action 'self'", "form-action 'self' " + " ".join(hosts))
    return response


HSTS_DEFAULT_MAX_AGE = 31_536_000  # one year


def hsts_max_age() -> int:
    """Configured HSTS max-age; None derives it from the WebAuthn origin, so an
    https instance gets HSTS without extra env and local http dev never does."""
    from ocellio.settings import settings
    if settings.hsts_max_age is not None:
        return max(settings.hsts_max_age, 0)
    return HSTS_DEFAULT_MAX_AGE if settings.rp_origin.startswith("https://") else 0


class TransportSecurityMiddleware:
    """Pure ASGI (SSE-safe): HSTS and nosniff on EVERY response (a52).

    apply_security_headers() only covers rendered pages, so /health, /mcp,
    /.well-known, /admin/* and the OAuth JSON went out without them (readiness
    review 2026-10-13). Headers a route already set are left alone."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        max_age = hsts_max_age()

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                if max_age and b"strict-transport-security" not in present:
                    headers.append((b"strict-transport-security",
                                    f"max-age={max_age}".encode("latin-1")))
                if b"x-content-type-options" not in present:
                    headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
