"""S4 request dependencies: pool/embedder accessors, session→AuthContext,
?next open-redirect guard, and the short-lived flash cookie."""
from __future__ import annotations

import json
import uuid as _uuid
from typing import Any
from urllib.parse import urlsplit

import asyncpg
from fastapi import Request
from starlette.responses import Response

from ocellio.auth import credential
from ocellio.auth.effective import may_open_web_session
from ocellio.auth.scope import AuthContext, Scope
from ocellio.web import i18n
from ocellio.auth.sessions import resolve_session
# Re-export: the web routers import the pool dependency from here.
from ocellio.db.deps import get_pool as get_pool

FLASH_COOKIE = "ocellio_flash"
_FLASH_MAX_AGE = 30  # seconds


class RedirectToLogin(Exception):
    """Raised by require_session when no active session; handler 302s to /login?next=."""

    def __init__(self, next_path: str) -> None:
        super().__init__("login required")
        self.next_path = next_path


def get_embedder(request: Request):
    """Read the warm Embedder off app.state."""
    return request.app.state.embedder  # type: ignore[attr-defined]


def validate_next(raw: str | None) -> str:
    """Same-origin path guard for ?next (S4 §15.3).

    Accept only a same-origin path beginning with a single '/'. Reject
    protocol-relative ('//host'), backslash variants ('/\\host' — browsers
    normalize '\\' to '/' in the authority, so it escapes off-origin),
    absolute URLs (scheme/netloc), empty, and control chars (incl. 0x7f).
    """
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return "/"
    if "\\" in raw:  # WHATWG: backslash is treated as '/' in the authority
        return "/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw):
        return "/"
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:  # belt-and-suspenders: no off-origin target
        return "/"
    return raw


def is_valid_uuid(value: str | None) -> bool:
    """True if value parses as a UUID — used to 404 (not 500) on malformed ids."""
    if not value:
        return False
    try:
        _uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def normalize_uuid(value: str | None) -> str | None:
    """Canonical lowercase-hyphenated UUID, or None. Python's uuid.UUID also
    accepts urn:uuid:/braced/uppercase forms which asyncpg's ::uuid codec
    rejects or which break string comparison against row ids — normalise once
    at every parse site instead of just validating."""
    if not value:
        return None
    try:
        return str(_uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


async def load_auth_context(conn: asyncpg.Connection, user_id: str) -> AuthContext:
    """Build the human session AuthContext from the users row (Seam G).

    Human session scope is unrestricted within tenancy: contexts=None, kinds=None.
    permission='admin' iff users.is_admin, else 'write'. token_kind='session'.
    Secret-body redaction in the browser is unconditional regardless of admin (§6).
    """
    row = await conn.fetchrow(
        "SELECT id, name, is_admin, is_active, locale FROM users WHERE id = $1::uuid", user_id
    )
    if row is None or not row["is_active"] or not await may_open_web_session(conn, user_id):
        # AO2: also an agent or a ceilinged human (no web session for them).
        # Treat a deleted/deactivated user mid-session as logged out.
        raise RedirectToLogin("/")
    if row["locale"]:
        # The account's UI language wins over the device cookie (task 06b09311).
        i18n.set_locale(row["locale"])
    scope = Scope(
        permission="admin" if row["is_admin"] else "write",
        contexts=None,
        kinds=None,
    )
    credential.set_current(user_id, "session", None)   # G10
    return AuthContext(scope=scope, user_id=user_id, actor_id=user_id, token_kind="session",
                       display_name=row["name"])


async def require_session(request: Request, pool: asyncpg.Pool) -> AuthContext:
    """Resolve the ocellio_session cookie → AuthContext, or raise RedirectToLogin."""
    user_id = await resolve_session(request, pool)
    if user_id is None:
        # Keep the query string so e.g. an OAuth callback survives a re-login
        # (?code=&state= would otherwise be dropped on the way through /login).
        q = request.url.query
        raise RedirectToLogin(request.url.path + (f"?{q}" if q else ""))
    async with pool.acquire() as conn:
        auth = await load_auth_context(conn, user_id)
    # Stash for render(): lets base.html expose admin-only nav without every
    # handler having to thread is_admin into its template context.
    request.state.auth = auth
    return auth


def set_flash(response: Response, **payload: str) -> None:
    """One-shot post-redirect message cookie (httpOnly, SameSite=Lax, 30s).

    Lax so the flash survives redirect chains initiated cross-site (the GitHub
    OAuth callback): with Strict, "GitHub connected" would never be shown."""
    response.set_cookie(
        FLASH_COOKIE,
        json.dumps(payload),
        max_age=_FLASH_MAX_AGE,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )


def consume_flash(request: Request) -> dict[str, Any] | None:
    """Read (caller must clear) the flash cookie. Returns parsed payload or None."""
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def clear_flash(response: Response) -> None:
    response.set_cookie(FLASH_COOKIE, "", max_age=0, path="/", httponly=True,
                        secure=True, samesite="lax")
