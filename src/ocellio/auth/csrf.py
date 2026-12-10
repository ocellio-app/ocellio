"""
ocellio.auth.csrf — shared CSRF double-submit cookie helpers.

Used by session-gated state-changing endpoints (passkey register, OAuth authorize).

Pattern: the server generates a random CSRF token and sets it as a non-HttpOnly
cookie (ocellio_csrf).  The client must echo the same value in the X-CSRF-Token
request header or a csrf_token form field.  The server compares the two values
with hmac.compare_digest (timing-safe) and rejects missing/mismatched values
with HTTP 403.

This pattern is safe because:
  - The CSRF cookie is readable only by same-origin JavaScript.
  - A cross-site forged request cannot read the cookie and therefore cannot
    include the matching header value.
  - SameSite=Lax on the CSRF cookie provides defence in depth.
"""
from __future__ import annotations

import hmac
import secrets

from fastapi import HTTPException, Request, status
from fastapi.responses import Response


# The shared CSRF cookie name used across all endpoints.
CSRF_COOKIE = "ocellio_csrf"

# Max-Age for the CSRF cookie (10 minutes — matches the consent form TTL).
_CSRF_MAX_AGE = 600


def generate_csrf_token() -> str:
    """Generate a cryptographically random URL-safe CSRF token (256-bit)."""
    return secrets.token_urlsafe(32)


def set_csrf_cookie(response: Response, token: str) -> None:
    """
    Set the ocellio_csrf cookie on the response.

    The cookie is intentionally NOT HttpOnly so that JavaScript can read it
    and echo it back in the X-CSRF-Token header.  Secure=True and SameSite=Lax
    provide defence in depth.

    Args:
        response: FastAPI/Starlette Response.
        token:    The CSRF token value to set.
    """
    response.set_cookie(
        CSRF_COOKIE,
        token,
        httponly=False,
        samesite="lax",
        secure=True,
        max_age=_CSRF_MAX_AGE,
    )


def require_csrf(request: Request) -> None:
    """
    Enforce the double-submit CSRF check on the request.

    Reads the ocellio_csrf cookie and compares it timing-safely against:
      1. The X-CSRF-Token request header, or
      2. (fallback) a csrf_token form field — callers that embed a hidden form
         field can rely on this path; header takes precedence.

    Raises HTTP 403 if:
      - The cookie is absent or empty.
      - No X-CSRF-Token header and no csrf form field value was provided
        (callers must pass the extracted form-field value explicitly via
        `csrf_token_from_form` when using form submissions).

    Note: for form-based submissions, the caller must pass the form-field
    value because FastAPI body parsing is single-use.  For JSON/XHR requests
    only the header path is used.

    Args:
        request: The incoming FastAPI Request.

    Raises:
        HTTPException(403): on missing or mismatched CSRF token.
    """
    cookie_val: str = request.cookies.get(CSRF_COOKIE, "")
    if not cookie_val:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_missing")

    submitted: str = request.headers.get("x-csrf-token", "")
    if not submitted:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_missing")

    if not hmac.compare_digest(submitted.encode(), cookie_val.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_mismatch")


def require_csrf_form(request: Request, csrf_token: str) -> None:
    """
    Enforce CSRF for form-based POST submissions.

    Same logic as require_csrf but accepts the form-field value directly
    (since the body is consumed by FastAPI's Form parsing before this helper
    would be called).  Falls back to the X-CSRF-Token header if the form
    field is empty.

    Args:
        request:    The incoming FastAPI Request.
        csrf_token: The value of the csrf_token hidden form field.

    Raises:
        HTTPException(403): on missing or mismatched CSRF token.
    """
    cookie_val: str = request.cookies.get(CSRF_COOKIE, "")
    if not cookie_val:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_missing")

    # Form field takes precedence; fall back to header.
    submitted: str = csrf_token or request.headers.get("x-csrf-token", "")
    if not submitted:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_missing")

    if not hmac.compare_digest(submitted.encode(), cookie_val.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf_mismatch")
