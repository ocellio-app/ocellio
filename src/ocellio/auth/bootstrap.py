"""
ocellio.auth.bootstrap — admin bootstrap for first-run initialisation.

Locked auth contracts:
- ensure_admin(pool, admin_token_hash):
    If zero users exist, create one admin user + a personal_tokens row
    with the given pre-computed token_hash, permission='admin',
    contexts=None (unrestricted), kinds=None (unrestricted).
    Idempotent: if any user already exists, this is a no-op.
- The caller supplies an already-hashed value (SHA-256 hex digest of a
  pt_ plaintext token).  This function does NOT hash it again.
- Only the hash is stored; the plaintext never touches this function.
- The token is immediately resolvable via resolve_scope_from_token.
- sync_admin_login_token(pool, admin_token_hash) (a50):
    The env admin token is the admin's web sign-in (token → passkey). A
    rotated env hash re-keys that personal token on the next start, so the
    old value dies everywhere and the new one signs in.

Typical call site (api.py lifespan):
    admin_hash = settings.admin_token_hash
    if admin_hash:
        await ensure_admin(pool, admin_hash)
        await sync_admin_login_token(pool, admin_hash)
"""
from __future__ import annotations

import logging
import re

import asyncpg

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.scope import Scope
from ocellio.auth.users import create_personal_token, create_user

log = logging.getLogger("ocellio.auth.bootstrap")

_MAX_BOOTSTRAP_RETRIES = 3

# Label of the admin's personal token that carries the env admin token. The sync
# below takes the EARLIEST row with this label — the one ensure_admin seeded at
# first start, before any other token existed. Every create path refuses the
# label (is_reserved_label), so no later row can be mistaken for it.
ADMIN_LOGIN_LABEL = "bootstrap-admin"

# Label the old row gets when the binding moves to another token ('rebound').
RETIRED_LABEL = "bootstrap-admin-retired"

# hash_token output: sha256 hex digest, lowercase, 64 characters.
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def is_reserved_label(label: str | None) -> bool:
    """True for the admin sign-in label in any case or spacing (a50). The token
    create paths (web form, /users, POST /auth/tokens) refuse it."""
    return (label or "").strip().lower() == ADMIN_LOGIN_LABEL


async def ensure_admin(pool: asyncpg.Pool, admin_token_hash: str) -> None:
    """
    Bootstrap an admin user + personal token if the users table is empty.

    Parameters
    ----------
    pool:
        An open asyncpg connection pool (already connected to a migrated DB).
    admin_token_hash:
        The SHA-256 hex digest of the pt_ token to store.  Must be produced
        by ``ocellio.auth.tokens.hash_token(plaintext)`` before calling here.
        The function stores this value verbatim — it does NOT re-hash it.

    Behaviour
    ---------
    - Wraps the SELECT-count + INSERT into a single SERIALIZABLE transaction
      to prevent a race between two concurrent startup workers both seeing
      zero users and both inserting.
    - On ``asyncpg.SerializationError`` (the losing concurrent worker's
      transaction is rolled back by Postgres), retries up to
      ``_MAX_BOOTSTRAP_RETRIES`` times.  On each retry it re-reads the user
      count in a fresh transaction; if another worker has already inserted a
      user the retry exits cleanly as a no-op.  If all retries are exhausted
      without success the final ``SerializationError`` is re-raised.
    """
    last_exc: asyncpg.SerializationError | None = None
    for _attempt in range(_MAX_BOOTSTRAP_RETRIES):
        try:
            async with pool.acquire() as conn:
                async with conn.transaction(isolation="serializable"):
                    row = await conn.fetchrow("SELECT COUNT(*) AS cnt FROM users")
                    if row["cnt"] > 0:
                        # At least one user exists — no-op.
                        return

                    admin_scope = Scope(
                        permission="admin",
                        contexts=None,
                        kinds=None,
                    )
                    user = await create_user(
                        conn,
                        name="admin",
                        is_admin=True,
                        email="admin@internal.ocellio",
                    )
                    await create_personal_token(
                        conn,
                        user_id=user["id"],
                        token_hash=admin_token_hash,
                        scope=admin_scope,
                        label=ADMIN_LOGIN_LABEL,
                    )
            return  # committed successfully
        except asyncpg.SerializationError as exc:
            last_exc = exc
            # Another concurrent worker may have committed — re-check on the
            # next iteration; if a user now exists we will exit cleanly.
            continue

    # All retries exhausted — re-raise the last serialisation failure.
    if last_exc is not None:
        raise last_exc


async def sync_admin_login_token(pool: asyncpg.Pool, admin_token_hash: str) -> str:
    """
    Re-key the admin's sign-in token to the current env admin token (a50).

    ensure_admin seeds the admin's personal token ``bootstrap-admin`` with the
    env hash: the admin's web sign-in starts with OCELLIO_ADMIN_TOKEN, then the
    passkey. Rotating only the env hash left that row on the OLD value — the
    old token kept working for sign-in and MCP, and revoking the row locked
    the admin out of the web UI (incident 06ad05fd, 2026-10-14). On every
    start the env therefore wins. The row is the EARLIEST ``bootstrap-admin``
    row — the one ensure_admin seeded; a later row with that label (another
    admin's, from a create path without the reservation) is never touched.

    - hash differs (rotated): the row takes the new hash and becomes a working
      sign-in again — not revoked, no expiry, admin scope without context or
      kind limit, last_used_at cleared (the old key's last use goes into the
      token_rotated event). The old value stops working everywhere. This is
      also the break-glass path: a new env token plus a redeploy restores
      sign-in.
    - hash equal: nothing changes; a deliberate revoke stays revoked.
    - another token already holds the new hash (UNIQUE), e.g. the new admin
      token was minted inside ocellio: if it is the same admin's active sign-in
      token, the binding moves to it ('rebound') — the old row is revoked and
      loses the label, the env token's row takes the label (admin, no expiry),
      so the old value dies now and the next rotation re-keys the right row.
      Otherwise nothing changes and an error is logged ('conflict').
    - no such row, or its user is no active admin: nothing changes, warning.
    - the env value is no lowercase sha256 hex digest (uppercase, a pasted
      ``shasum`` line, whitespace): nothing changes, an error is logged. Such a
      value matches no token anyway; re-keying to it would kill the working
      sign-in for nothing.

    The UPDATE re-checks the hash it read, so of two workers starting at once
    exactly one re-keys (and writes the token_rotated auth event).

    Returns 'rotated' | 'unchanged' | 'rebound' | 'missing' | 'conflict' | 'invalid'.
    """
    if not _SHA256_HEX.fullmatch(admin_token_hash):
        log.error("OCELLIO_ADMIN_TOKEN_HASH is not a lowercase sha256 hex digest — "
                  "admin sign-in token left unchanged")
        return "invalid"
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT pt.id, pt.user_id, pt.token_hash, pt.revoked_at,
                      pt.last_used_at, (u.is_admin AND u.is_active) AS admin_ok
                 FROM personal_tokens pt JOIN users u ON u.id = pt.user_id
                WHERE pt.label = $1
                ORDER BY pt.created_at, pt.id
                LIMIT 1""",
            ADMIN_LOGIN_LABEL,
        )
        if row is None or not row["admin_ok"]:
            log.warning("admin sign-in token %r not found for an active admin — env "
                        "admin token is not a web sign-in", ADMIN_LOGIN_LABEL)
            return "missing"
        if row["token_hash"] == admin_token_hash:
            return "unchanged"
        try:
            rekeyed = await conn.fetchval(
                """UPDATE personal_tokens
                      SET token_hash = $2, revoked_at = NULL, expires_at = NULL,
                          last_used_at = NULL, scope_permission = 'admin',
                          scope_contexts = NULL, scope_kinds = NULL
                    WHERE id = $1 AND token_hash = $3
                RETURNING id""",
                row["id"], admin_token_hash, row["token_hash"],
            )
        except asyncpg.UniqueViolationError:
            holder = await _env_sign_in_of_same_admin(conn, row, admin_token_hash)
            if holder is None:
                log.error("admin sign-in token not re-keyed: another token already "
                          "holds the env admin token hash and is not this admin's "
                          "sign-in — the old value stays valid; fix "
                          "OCELLIO_ADMIN_TOKEN_HASH or revoke under /settings/sign-in")
                return "conflict"
            if not await _move_binding(conn, row, holder):
                return "unchanged"  # a concurrent start moved it first
            log.warning("env admin token is another token of the admin: binding moved "
                        "to it, the old admin sign-in token is revoked")
            await emit_auth_event(
                pool, event_type="token_revoked", user_id=str(row["user_id"]),
                actor="system:sync_admin_login_token", source="ops",
                detail={"token_id": str(row["id"]), "label": ADMIN_LOGIN_LABEL,
                        "reason": "env_admin_token_is_another_token",
                        "env_token_id": holder})
            return "rebound"
    if rekeyed is None:
        return "unchanged"  # a concurrent start re-keyed it first
    log.warning("admin sign-in token re-keyed to the rotated env admin token")
    last = row["last_used_at"]
    await emit_auth_event(
        pool, event_type="token_rotated", user_id=str(row["user_id"]),
        actor="system:sync_admin_login_token", source="ops",
        detail={"token_id": str(row["id"]), "label": ADMIN_LOGIN_LABEL,
                "was_revoked": row["revoked_at"] is not None,
                "old_last_used_at": last.isoformat() if last else None})
    return "rotated"


async def _env_sign_in_of_same_admin(conn: asyncpg.Connection, row: asyncpg.Record,
                                     admin_token_hash: str) -> str | None:
    """Id of the token holding the env hash if it is the same admin's active
    sign-in token, else None. Only then may the binding move: for another
    user's token, or a restricted or inactive one, revoking the old row could
    lock the admin out."""
    holder = await conn.fetchrow(
        """SELECT id, user_id, scope_permission, scope_contexts, scope_kinds
             FROM personal_tokens
            WHERE token_hash = $1 AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())""",
        admin_token_hash,
    )
    if holder is None or holder["user_id"] != row["user_id"]:
        return None
    if not Scope(permission=holder["scope_permission"], contexts=holder["scope_contexts"],
                 kinds=holder["scope_kinds"]).opens_web_session():
        return None
    return str(holder["id"])


async def _move_binding(conn: asyncpg.Connection, row: asyncpg.Record, holder: str) -> bool:
    """Make the env token's row the admin sign-in row, in one transaction: the
    old row is revoked and drops the label; the holder takes the label and the
    shape of the admin sign-in (admin, no limit, no expiry). False if a
    concurrent start already moved it (the old row no longer has the label)."""
    async with conn.transaction():
        moved = await conn.fetchval(
            """UPDATE personal_tokens
                  SET revoked_at = COALESCE(revoked_at, now()), label = $2
                WHERE id = $1 AND label = $3
            RETURNING id""",
            row["id"], RETIRED_LABEL, ADMIN_LOGIN_LABEL,
        )
        if moved is None:
            return False
        await conn.execute(
            """UPDATE personal_tokens
                  SET label = $2, expires_at = NULL, scope_permission = 'admin',
                      scope_contexts = NULL, scope_kinds = NULL
                WHERE id = $1::uuid""",
            holder, ADMIN_LOGIN_LABEL,
        )
    return True


async def env_login_armed(conn: asyncpg.Connection, admin_token_hash: str) -> bool:
    """Task 06ad32b8-f988 (owner 2026-11-27 "emergency key only"): once the admin
    has a passkey, the env admin token starts a web sign-in only once after
    each rotation. sync_admin_login_token clears last_used_at when it re-keys
    the row; the token step sets it (find_active_personal_token_by_hash), so
    that one sign-in disarms it until the next rotation and redeploy."""
    return bool(await conn.fetchval(
        """SELECT 1 FROM personal_tokens
            WHERE token_hash = $1 AND revoked_at IS NULL AND last_used_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())""",
        admin_token_hash))
