"""
ocellio.auth.users — users and personal_tokens repository.

All DB operations use a passed-in asyncpg connection so callers can
compose them inside their own transactions.

Locked auth contracts:
- Only SHA-256 hex digests (token_hash) are stored; plaintext tokens are
  never written to the DB.
- find_active_personal_token_by_hash performs a single atomic UPDATE …
  RETURNING that sets last_used_at in the same statement (AUTH-4: atomic
  lock-free lookup+touch — no SELECT FOR UPDATE SKIP LOCKED).
- Active = not revoked (revoked_at IS NULL) AND not expired
  (expires_at IS NULL OR expires_at > now()) AND user.is_active.
"""
from __future__ import annotations

import uuid
from typing import Any

import asyncpg

from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import InvalidScopeValue, canonicalize_scope


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------


async def create_user(
    conn: asyncpg.Connection,
    *,
    name: str,
    is_admin: bool,
    email: str | None = None,
) -> dict[str, Any]:
    """
    Insert a new user row.  Returns a dict with all columns.

    If *email* is not provided a unique placeholder is generated so the
    NOT NULL UNIQUE constraint is satisfied.  This is used for bootstrap
    and machine-only users; human accounts supply a real email.
    """
    if email is None:
        email = f"auto+{uuid.uuid4().hex}@internal.ocellio"

    row = await conn.fetchrow(
        """
        INSERT INTO users (name, email, is_admin)
        VALUES ($1, $2, $3)
        RETURNING id, name, email, is_admin, is_active, created_at, updated_at
        """,
        name,
        email,
        is_admin,
    )
    return _row_to_dict(row)


async def find_user(
    conn: asyncpg.Connection,
    user_id: str,
) -> dict[str, Any] | None:
    """
    Look up a user by UUID string.  Returns None if not found.
    """
    row = await conn.fetchrow(
        """
        SELECT id, name, email, is_admin, is_active, created_at, updated_at
        FROM users
        WHERE id = $1::uuid
        """,
        user_id,
    )
    return _row_to_dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# personal_tokens
# ---------------------------------------------------------------------------


async def create_personal_token(
    conn: asyncpg.Connection,
    *,
    user_id: str,
    token_hash: str,
    scope: Scope,
    label: str | None = None,
    expires_at: Any = None,
) -> dict[str, Any]:
    """
    Insert a personal_tokens row.

    Only *token_hash* (SHA-256 hex) is stored — the caller hashes the
    plaintext before passing it here.  The plaintext is never written to
    the DB.

    The scope is canonicalized first (ADR 2026-07-02, F040): this is the one
    function every pt_ creator goes through, so API, self-service and admin
    creation all store canonical context/kind names. Raises InvalidScopeValue
    for a blank scope entry.

    Returns a dict of all columns plus ``scope_hints`` (resolve hints as
    dicts: auto-mapped, near-match and unknown scope values).
    """
    if scope.permission == "admin" and await conn.fetchval(
            "SELECT principal_type = 'agent' FROM users WHERE id = $1::uuid", str(user_id)):
        # AO2 (ADR-AO E1): an agent is never admin — not even on paper.
        raise InvalidScopeValue("an agent cannot hold an admin-scoped token")
    scope, hints = await canonicalize_scope(conn, scope)
    row = await conn.fetchrow(
        """
        INSERT INTO personal_tokens
            (user_id, token_hash, label, scope_permission, scope_contexts,
             scope_kinds, expires_at)
        VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)
        RETURNING id, user_id, token_hash, label, scope_permission,
                  scope_contexts, scope_kinds, created_at, expires_at,
                  revoked_at, last_used_at
        """,
        user_id,
        token_hash,
        label,
        scope.permission,
        scope.contexts,
        scope.kinds,
        expires_at,
    )
    return {**_row_to_dict(row), "scope_hints": [h.__dict__ for h in hints]}


async def find_active_personal_token_by_hash(
    conn: asyncpg.Connection,
    token_hash: str,
) -> dict[str, Any] | None:
    """
    Atomic lock-free lookup + touch for a personal token (AUTH-4 fix).

    Uses a single UPDATE … RETURNING statement so that:
    - last_used_at is set in the same round-trip (no TOCTOU).
    - No SELECT FOR UPDATE / SKIP LOCKED: concurrent requests for the
      same valid token all succeed instead of spuriously returning None.

    Active criteria (all enforced in the WHERE clause):
    - revoked_at IS NULL
    - expires_at IS NULL OR expires_at > now()
    - users.is_active = true  (deactivated users' tokens are rejected)

    Returns None (not a 401) so that higher-level callers decide the HTTP
    error.  Returns the full row dict on success with last_used_at already
    updated in the DB.  A single UPDATE is inherently atomic — no explicit
    transaction wrapper is needed.
    """
    # AO1: an admin-scoped token of a user who is no longer admin (role
    # changed) resolves as write — the role decides, not the stored scope.
    row = await conn.fetchrow(
        """UPDATE personal_tokens pt
              SET last_used_at = now()
             FROM users u
            WHERE pt.token_hash = $1
              AND pt.revoked_at IS NULL
              AND (pt.expires_at IS NULL OR pt.expires_at > now())
              AND u.id = pt.user_id AND u.is_active
            RETURNING pt.id, pt.user_id, pt.token_hash, pt.label,
                      CASE WHEN pt.scope_permission = 'admin' AND NOT u.is_admin
                           THEN 'write' ELSE pt.scope_permission
                      END AS scope_permission,
                      pt.scope_contexts, pt.scope_kinds,
                      pt.created_at, pt.expires_at, pt.revoked_at,
                      pt.last_used_at""",
        token_hash,
    )
    return _normalize(row) if row is not None else None


async def list_personal_tokens_for_user(
    conn: asyncpg.Connection, user_id: str
) -> list[dict[str, Any]]:
    """List a user's own personal tokens for the /tokens management page
    (newest first). Only hashes are stored — plaintext is never returned."""
    rows = await conn.fetch(
        """SELECT id, label, scope_permission, scope_contexts, scope_kinds,
                  created_at, expires_at, revoked_at, last_used_at
             FROM personal_tokens WHERE user_id = $1::uuid
            ORDER BY created_at DESC""",
        str(user_id),
    )
    return [_normalize(r) for r in rows]


async def revoke_personal_token(
    conn: asyncpg.Connection, token_id: str, user_id: str
) -> bool:
    """Revoke a single personal token BY ID, scoped to its owner in SQL (no
    cross-user revoke). Returns True if a row was revoked."""
    row = await conn.fetchrow(
        """UPDATE personal_tokens SET revoked_at = now()
            WHERE id = $1::uuid AND user_id = $2::uuid AND revoked_at IS NULL
            RETURNING id""",
        str(token_id), str(user_id),
    )
    return row is not None


async def list_users(conn: asyncpg.Connection) -> list[dict[str, Any]]:
    """List all users for the admin /users page (newest first)."""
    rows = await conn.fetch(
        """SELECT id, name, email, is_admin, is_active, principal_type,
                  owner_id, created_at, updated_at
             FROM users ORDER BY created_at DESC""")
    return [_row_to_dict(r) for r in rows]


async def deactivate_user(conn: asyncpg.Connection, user_id: str) -> bool:
    """Soft-delete a user (is_active=false). Terminal (v1 has no reactivate).
    Returns True if a row changed."""
    row = await conn.fetchrow(
        "UPDATE users SET is_active = false, updated_at = now() "
        "WHERE id = $1::uuid AND is_active = true RETURNING id",
        str(user_id))
    return row is not None


async def revoke_all_personal_tokens(conn: asyncpg.Connection, user_id: str) -> int:
    """Revoke all of a user's personal tokens (used by admin reset-token before
    issuing a fresh one). Returns the count revoked."""
    result = await conn.execute(
        "UPDATE personal_tokens SET revoked_at = now() "
        "WHERE user_id = $1::uuid AND revoked_at IS NULL",
        str(user_id))
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _row_to_dict(row: asyncpg.Record) -> dict[str, Any]:
    """Convert an asyncpg Record to a plain dict, casting UUIDs to str."""
    result: dict[str, Any] = dict(row)
    # asyncpg returns uuid columns as uuid.UUID objects; normalise to str
    for key in ("id", "user_id", "owner_id"):
        if key in result and result[key] is not None:
            result[key] = str(result[key])
    return result


def _normalize(row: asyncpg.Record) -> dict[str, Any]:
    """
    Normalise a personal_tokens RETURNING row for use by resolve_scope.

    - Casts UUID columns to str.
    - List-copies scope_contexts / scope_kinds so the caller gets mutable
      plain lists (not the asyncpg array wrapper) — same as before.
    """
    result = _row_to_dict(row)
    for key in ("scope_contexts", "scope_kinds"):
        if result.get(key) is not None:
            result[key] = list(result[key])
    return result
