"""
ocellio.auth.sessions — session token generation, storage, and resolution (S2-C-3).

Locked auth contracts:
- Token prefix: 'st_', 32 base62 body chars (total 35 chars).
- Only SHA-256 hex digest stored in user_sessions.token_hash; plaintext returned
  to caller once, never persisted.
- find_active_session: single atomic UPDATE … RETURNING that renews the sliding TTL
  (AUTH-4: lock-free, no SKIP LOCKED, no separate SELECT).
- Active criteria: revoked_at IS NULL AND expires_at > now().
- Default TTL: 8 hours.  Renewed on activity (expires_at bumped on each find).
- Session cookie attributes: HttpOnly, Secure, SameSite=Lax, Path=/, Max-Age=28800.
- resolve_session dependency: extracts ocellio_session cookie → returns user_id str or None.
- No session fixation: caller must always create a new session after successful
  WebAuthn login (do NOT reuse an existing token).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import asyncpg
from fastapi import Request
from fastapi.responses import Response

from ocellio.auth.tokens import hash_token, _base62_body

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COOKIE_NAME = "ocellio_session"
COOKIE_MAX_AGE = 8 * 60 * 60  # 8 hours in seconds
_DEFAULT_TTL = timedelta(hours=8)
SESSION_TTL_SECONDS = 8 * 60 * 60  # used in atomic UPDATE interval expression


# ---------------------------------------------------------------------------
# Token generation
# ---------------------------------------------------------------------------


def generate_session_token() -> str:
    """
    Generate a session token: 'st_' + 32 uniformly random base62 chars.

    Returns the plaintext token (35 chars total).  Only the SHA-256 hash
    should be stored; the plaintext must be set as the cookie value exactly
    once and never persisted.

    Note: 'st' (2) + '_' (1) + 32 base62 = 35 chars total.
    The body is 32 chars to match the pt_/ot_ 35-char token contract.
    """
    return f"st_{_base62_body(32)}"


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class WebSessionRefused(Exception):
    """AO2: this principal may not hold a web session (agent, or a human
    with a ceiling the web cannot honour)."""


async def create_session(
    conn: asyncpg.Connection,
    user_id: str,
    *,
    ttl: timedelta | None = None,
    ip: str | None = None,
    ua: str | None = None,
) -> str:
    """
    Create a new user session row and return the plaintext st_ token.

    Only the SHA-256 hash of the token is persisted (locked contract: only hashes
    stored).  The plaintext is returned to the caller once; it must be set as
    the ocellio_session cookie and never logged or stored elsewhere.

    Args:
        conn:    asyncpg connection (caller manages transaction/acquire).
        user_id: UUID str of the authenticated user.
        ttl:     Session lifetime.  Defaults to 8 hours.
        ip:      Optional client IP for the created_ip column.
        ua:      Optional User-Agent string.

    Returns:
        Plaintext session token (starts with 'st_').
    """
    # AO2: last line of defence — the login routes refuse earlier.
    from ocellio.auth.effective import may_open_web_session
    if not await may_open_web_session(conn, user_id):
        raise WebSessionRefused(str(user_id))
    effective_ttl = ttl if ttl is not None else _DEFAULT_TTL
    token = generate_session_token()
    token_hash = hash_token(token)

    await conn.execute(
        """
        INSERT INTO user_sessions (user_id, token_hash, expires_at, created_ip, user_agent)
        VALUES (
            $1::uuid,
            $2,
            now() + $3::interval,
            $4::inet,
            $5
        )
        """,
        str(user_id),
        token_hash,
        # asyncpg accepts timedelta for interval
        effective_ttl,
        ip,
        ua,
    )
    return token


async def find_active_session(
    conn: asyncpg.Connection,
    token: str,
) -> dict[str, Any] | None:
    """
    Atomically look up and touch an active session row (lock-free).

    Uses a single UPDATE … RETURNING that simultaneously validates the session
    (revoked_at IS NULL AND expires_at > now()) and renews the sliding TTL.
    This eliminates the SKIP LOCKED TOCTOU bug: concurrent requests for the
    SAME session all succeed rather than racing on a row-level lock.

    Returns {id: str, user_id: str} for an active session, or None if:
    - Token unknown.
    - Session revoked (revoked_at IS NOT NULL).
    - Session expired (expires_at <= now()).

    Args:
        conn:  asyncpg connection.  Must be acquired from the pool before calling.
        token: Plaintext st_ session token extracted from the cookie.
    """
    if not token or not token.startswith("st_"):
        return None

    token_hash = hash_token(token)

    row = await conn.fetchrow(
        """UPDATE user_sessions
              SET last_active = now(), expires_at = now() + ($2 || ' seconds')::interval
            WHERE token_hash = $1 AND revoked_at IS NULL AND expires_at > now()
            RETURNING id, user_id""",
        token_hash, str(SESSION_TTL_SECONDS))
    return {"id": str(row["id"]), "user_id": str(row["user_id"])} if row else None


async def revoke_session(
    conn: asyncpg.Connection,
    token: str,
) -> None:
    """
    Revoke a session by setting revoked_at = now() on the matching row.

    No-op if the token is unknown or already revoked.  Always succeeds without
    raising (callers typically invoke this on logout without caring whether the
    session existed).

    Args:
        conn:  asyncpg connection.
        token: Plaintext st_ session token.
    """
    if not token:
        return
    token_hash = hash_token(token)
    await conn.execute(
        """
        UPDATE user_sessions
           SET revoked_at = now()
         WHERE token_hash = $1
           AND revoked_at IS NULL
        """,
        token_hash,
    )


async def list_active_sessions(
    conn: asyncpg.Connection, user_id: str
) -> list[dict[str, Any]]:
    """List a user's active sessions (revoked_at IS NULL AND not expired) for the
    /sessions management page, newest first."""
    rows = await conn.fetch(
        """SELECT id, created_ip, user_agent, created_at, last_active, expires_at
             FROM user_sessions
            WHERE user_id = $1::uuid AND revoked_at IS NULL AND expires_at > now()
            ORDER BY created_at DESC""",
        str(user_id),
    )
    return [{**dict(r), "id": str(r["id"]),
             "created_ip": str(r["created_ip"]) if r["created_ip"] is not None else None}
            for r in rows]


async def revoke_session_by_id(
    conn: asyncpg.Connection, session_id: str, user_id: str
) -> bool:
    """Revoke a single session BY ID, scoped to its owner in SQL (no cross-user
    revoke). Returns True if a row was revoked."""
    row = await conn.fetchrow(
        """UPDATE user_sessions SET revoked_at = now()
            WHERE id = $1::uuid AND user_id = $2::uuid AND revoked_at IS NULL
            RETURNING id""",
        str(session_id), str(user_id),
    )
    return row is not None


async def resolve_session_row(
    request: Request, pool: asyncpg.Pool
) -> dict[str, Any] | None:
    """Return {id, user_id} for the CURRENT session — READ-ONLY (no TTL renewal),
    so the /sessions page (and the self-revoke guard) can identify the current
    session without silently extending it or skewing its displayed last_active.
    Use find_active_session only for genuine request authentication."""
    cookie_value = request.cookies.get(COOKIE_NAME)
    if not cookie_value or not cookie_value.startswith("st_"):
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT id, user_id FROM user_sessions
                WHERE token_hash = $1 AND revoked_at IS NULL AND expires_at > now()""",
            hash_token(cookie_value),
        )
    return {"id": str(row["id"]), "user_id": str(row["user_id"])} if row else None


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------


def set_session_cookie(response: Response, token: str) -> None:
    """
    Set the ocellio_session cookie on the response with locked security attributes:
    HttpOnly=True, Secure=True, SameSite=Lax, Path=/, Max-Age=28800 (8h).

    Lax, not Strict: the GitHub OAuth callback is a cross-site top-level GET
    (GitHub 302s the browser back to /integrations/github/callback) and Strict
    cookies are not sent on cross-site-initiated navigations — the connect flow
    would dead-end on the login page. CSRF stays covered: every mutating web
    endpoint is POST + double-submit token, and the callback GET is guarded by
    the gh_oauth_state cookie comparison.

    Args:
        response: FastAPI Response (or any Starlette Response subclass).
        token:    Plaintext st_ session token to set as the cookie value.
    """
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    """
    Clear the ocellio_session cookie by setting Max-Age=0.

    Used on logout or session revocation to instruct the browser to delete
    the cookie immediately.

    Args:
        response: FastAPI Response (or any Starlette Response subclass).
    """
    response.set_cookie(
        key=COOKIE_NAME,
        value="",
        max_age=0,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------


async def resolve_session(
    request: Request,
    pool: asyncpg.Pool,
) -> str | None:
    """
    FastAPI-compatible dependency: resolve the ocellio_session cookie to a user_id.

    Extracts the cookie value, calls find_active_session via an acquired connection,
    and returns the user_id str if the session is active.  Returns None if:
    - The cookie is absent.
    - The session is revoked, expired, or unknown.

    Callers that require authentication should treat None as unauthenticated and
    redirect to login or raise HTTPException(401).

    Args:
        request: FastAPI Request (cookie extracted from request.cookies).
        pool:    asyncpg Pool (injected by FastAPI's Depends mechanism or passed directly).

    Returns:
        user_id str if the session is active, else None.
    """
    cookie_value = request.cookies.get(COOKIE_NAME)
    if not cookie_value:
        return None

    async with pool.acquire() as conn:
        session = await find_active_session(conn, cookie_value)

    if session is None:
        return None

    return str(session["user_id"])
