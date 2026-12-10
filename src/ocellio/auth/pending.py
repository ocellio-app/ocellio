"""
ocellio.auth.pending — server-side pending-auth state for token-login onboarding.

v1 (plexus src/routes/auth.ts) stored the pending user id directly in a
5-minute cookie (plexus_pending_auth).  ocellio keeps the state server-side
following the webauthn_challenges pattern:

- The ocellio_pending cookie holds an opaque pa_ token (35 chars, same
  contract as pt_/st_); only its SHA-256 hash is persisted in pending_auth.
- TTL is exactly v1's 5 minutes, fixed — no sliding renewal (timeout forces
  re-entry of the token).
- Single-use: consume_pending is an atomic DELETE … RETURNING, so concurrent
  enrollment finishes cannot both succeed (AUTH-4 pattern).
- One per user: UNIQUE(user_id) + upsert — a repeated token login replaces
  the previous pending state (newest wins), bounding the table.
- Cookie attributes match v1: HttpOnly, Secure, SameSite=Strict, Path=/,
  Max-Age=300.
"""
from __future__ import annotations

from typing import Any

import asyncpg
from fastapi.responses import Response

from ocellio.auth.tokens import _base62_body, hash_token

PENDING_COOKIE = "ocellio_pending"
PENDING_TTL_SECONDS = 300  # 5 minutes — v1's PENDING_TTL_SECONDS


def generate_pending_token() -> str:
    """Generate a pending-auth token: 'pa_' + 32 uniformly random base62 chars."""
    return f"pa_{_base62_body(32)}"


async def create_pending_auth(conn: asyncpg.Connection, user_id: str) -> str:
    """Upsert THE pending_auth row for the user and return the plaintext pa_
    token (set as the cookie value once; only the hash is stored).

    One live pending per user (UNIQUE(user_id)): a repeated token login
    replaces the row atomically — newest login wins, the superseded pa_
    cookie is dead, and stale rows cannot accumulate."""
    token = generate_pending_token()
    await conn.execute(
        """INSERT INTO pending_auth (user_id, token_hash, expires_at)
           VALUES ($1::uuid, $2, now() + ($3 || ' seconds')::interval)
           ON CONFLICT (user_id) DO UPDATE
              SET token_hash = EXCLUDED.token_hash,
                  created_at = now(),
                  expires_at = EXCLUDED.expires_at""",
        str(user_id), hash_token(token), str(PENDING_TTL_SECONDS))
    return token


async def find_active_pending(
    conn: asyncpg.Connection, token: str
) -> dict[str, Any] | None:
    """Resolve a pending cookie to {user_id, name, is_admin, is_active} or None.

    No TTL renewal (v1: fixed 5-minute window — timeout forces re-entry of the
    token).  Inactive users ARE returned so the login page can render v1's
    "no longer active" error; enrollment endpoints must check is_active.
    """
    if not token or not token.startswith("pa_"):
        return None
    row = await conn.fetchrow(
        """SELECT p.user_id, u.name, u.is_admin, u.is_active
             FROM pending_auth p JOIN users u ON u.id = p.user_id
            WHERE p.token_hash = $1 AND p.expires_at > now()""",
        hash_token(token))
    if row is None:
        return None
    return {"user_id": str(row["user_id"]), "name": row["name"],
            "is_admin": row["is_admin"], "is_active": row["is_active"]}


async def consume_pending(conn: asyncpg.Connection, token: str) -> str | None:
    """Atomically consume the pending row (DELETE … RETURNING) — single-use.

    Returns the user_id str, or None if the token is unknown, expired, or
    already consumed.
    """
    if not token or not token.startswith("pa_"):
        return None
    row = await conn.fetchrow(
        """DELETE FROM pending_auth
            WHERE token_hash = $1 AND expires_at > now()
        RETURNING user_id""",
        hash_token(token))
    return str(row["user_id"]) if row else None


def set_pending_cookie(response: Response, token: str) -> None:
    """Set the ocellio_pending cookie (HttpOnly, Secure, SameSite=Strict, 5 min)."""
    response.set_cookie(PENDING_COOKIE, token, max_age=PENDING_TTL_SECONDS,
                        path="/", httponly=True, secure=True, samesite="strict")


def clear_pending_cookie(response: Response) -> None:
    """Clear the ocellio_pending cookie (Max-Age=0)."""
    response.set_cookie(PENDING_COOKIE, "", max_age=0, path="/",
                        httponly=True, secure=True, samesite="strict")
