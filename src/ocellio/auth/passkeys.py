"""
ocellio.auth.passkeys — passkeys repository + webauthn_challenges repository (S2-C-3).

Locked auth contracts:
- store_passkey: inserts a passkeys row; returns full row dict.  credential_id is
  base64url text; public_key is raw bytes (CBOR-encoded public key from the authenticator).
  sign_count is bigint; transports is a list of strings.
- find_passkey_by_credential_id: returns the row dict or None (no user-enumeration errors).
- update_sign_count: updates sign_count + last_used_at on the matching passkey row.
  Raises NonMonotonicSignCountError if new_count <= stored sign_count AND stored > 0.
  (When stored == 0, the authenticator may not support counter tracking; accept any value.)
  Raises LookupError if credential_id is not found.
- save_challenge: inserts a webauthn_challenges row with user_id, purpose (kind),
  challenge text, and TTL-derived expires_at.  Default TTL is 5 minutes.
- consume_challenge: atomically DELETEs the matching challenge row and returns
  the challenge str; returns None if not found, expired, or already consumed.
  Uses DELETE … RETURNING for atomicity (AUTH-4: single-use enforcement under concurrency).

All functions take an asyncpg.Connection and are composable inside caller transactions.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import asyncpg

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class NonMonotonicSignCountError(ValueError):
    """
    Raised when the new sign_count is not strictly greater than the stored one
    AND the stored count is > 0.

    Per WebAuthn §7.2 step 17: if storedSignCount > 0 and the new counter
    is <= stored, the authenticator may be cloned — reject the assertion.
    """

    def __init__(self, stored: int, received: int) -> None:
        super().__init__(
            f"Non-monotonic sign count rejected: stored={stored}, received={received}. "
            "Possible authenticator clone."
        )
        self.stored = stored
        self.received = received


# ---------------------------------------------------------------------------
# Passkeys repository
# ---------------------------------------------------------------------------

_DEFAULT_CHALLENGE_TTL = timedelta(minutes=5)
_CLEANUP_BATCH = 500


async def store_passkey(
    conn: asyncpg.Connection,
    *,
    user_id: str,
    credential_id: str,
    public_key: bytes,
    sign_count: int,
    transports: list[str],
    device_name: str | None = None,
) -> dict[str, Any]:
    """
    Insert a new passkey row and return the full row dict.

    Args:
        conn:          asyncpg connection.
        user_id:       UUID str of the owning user.
        credential_id: base64url-encoded credential ID from the authenticator.
        public_key:    Raw CBOR-encoded public key bytes returned by the authenticator.
        sign_count:    Initial sign counter (typically 0 at registration).
        transports:    Authenticator transports (e.g. ["internal", "usb"]).

    Returns:
        dict with keys: id, user_id, credential_id, public_key, sign_count,
                        transports, created_at, last_used_at.
    """
    row = await conn.fetchrow(
        """
        INSERT INTO passkeys (user_id, credential_id, public_key, sign_count,
                              transports, device_name)
        VALUES ($1::uuid, $2, $3, $4, $5, $6)
        RETURNING id, user_id, credential_id, public_key, sign_count,
                  transports, device_name, created_at, last_used_at
        """,
        str(user_id),
        credential_id,
        public_key,
        sign_count,
        transports,
        device_name,
    )
    return _row_to_dict(row)


async def find_passkey_by_credential_id(
    conn: asyncpg.Connection,
    credential_id: str,
) -> dict[str, Any] | None:
    """
    Look up a passkey by its credential_id.

    Returns the full row dict or None if not found.  Does not raise on miss
    so callers can handle the None without leaking whether a credential exists
    (no user-enumeration via errors).

    Args:
        conn:          asyncpg connection.
        credential_id: base64url-encoded credential ID to search for.
    """
    row = await conn.fetchrow(
        """
        SELECT id, user_id, credential_id, public_key, sign_count,
               transports, created_at, last_used_at
          FROM passkeys
         WHERE credential_id = $1
        """,
        credential_id,
    )
    return _row_to_dict(row) if row is not None else None


async def update_sign_count(
    conn: asyncpg.Connection,
    credential_id: str,
    new_count: int,
) -> None:
    """
    Atomically update the sign_count and last_used_at for the given credential_id.

    Monotonicity enforcement (WebAuthn §7.2 step 17) is performed in a single
    guarded UPDATE statement to eliminate the SELECT-then-UPDATE TOCTOU race
    (clone-detection bypass under concurrent requests).

    The UPDATE succeeds only when:
      new_count > sign_count  (strict increase), OR
      sign_count == 0         (authenticator does not track counter — allow any value).

    Raises:
        LookupError:              credential_id is not found.
        NonMonotonicSignCountError: new_count <= stored when stored > 0.

    Args:
        conn:          asyncpg connection.
        credential_id: base64url-encoded credential ID.
        new_count:     The new sign counter value from the authenticator assertion.
    """
    row = await conn.fetchrow(
        """UPDATE passkeys SET sign_count = $2, last_used_at = now()
            WHERE credential_id = $1 AND ($2 > sign_count OR sign_count = 0)
            RETURNING id""",
        credential_id, new_count)
    if row is None:
        # Distinguish unknown credential from non-monotonic count.
        exists = await conn.fetchval(
            "SELECT 1 FROM passkeys WHERE credential_id=$1", credential_id
        )
        if exists is None:
            raise LookupError(
                f"Passkey with credential_id={credential_id!r} not found."
            )
        # Credential exists but the guard failed → non-monotonic count.
        # Fetch stored count for the error message.
        stored_row = await conn.fetchrow(
            "SELECT sign_count FROM passkeys WHERE credential_id=$1", credential_id
        )
        stored_count: int = stored_row["sign_count"] if stored_row else 0
        raise NonMonotonicSignCountError(stored=stored_count, received=new_count)


async def list_passkeys_for_user(
    conn: asyncpg.Connection, user_id: str
) -> list[dict[str, Any]]:
    """List a user's own passkeys for the /passkeys management page (oldest first)."""
    rows = await conn.fetch(
        """SELECT id, credential_id, transports, device_name, created_at, last_used_at
             FROM passkeys WHERE user_id = $1::uuid ORDER BY created_at ASC""",
        str(user_id),
    )
    return [_row_to_dict(r) for r in rows]


async def count_passkeys_for_user(conn: asyncpg.Connection, user_id: str) -> int:
    """Count a user's passkeys (for the MAX_PASSKEYS cap + last-passkey guard)."""
    return int(await conn.fetchval(
        "SELECT count(*) FROM passkeys WHERE user_id = $1::uuid", str(user_id)))


async def delete_passkey_for_user(
    conn: asyncpg.Connection, user_id: str, credential_id: str
) -> bool:
    """Delete one of the user's OWN passkeys (owner-scoped in SQL). Returns True
    if a row was deleted. Caller enforces the last-passkey guard before calling."""
    row = await conn.fetchrow(
        "DELETE FROM passkeys WHERE user_id = $1::uuid AND credential_id = $2 RETURNING id",
        str(user_id), credential_id,
    )
    return row is not None


# ---------------------------------------------------------------------------
# WebAuthn challenges repository
# ---------------------------------------------------------------------------


async def save_challenge(
    conn: asyncpg.Connection,
    user_id: str | None,
    challenge: str,
    kind: str,
    *,
    ttl: timedelta | None = None,
) -> None:
    """
    Persist a WebAuthn challenge to the database (multi-worker safe).

    v1 used an in-memory Map which breaks with multiple workers.  v2 stores
    challenges in the webauthn_challenges table.  Challenges are single-use
    (consume_challenge deletes the row atomically).

    Args:
        conn:      asyncpg connection.
        user_id:   UUID str of the user the challenge is issued to, or None for
                   a usernameless login challenge (resolved at finish from the
                   returned credential_id). Requires the nullable column (0007).
        challenge: The challenge bytes/string (typically base64url).
        kind:      Purpose tag: 'register' | 'login' | 'stepup:<action>'.
        ttl:       Challenge lifetime.  Defaults to 5 minutes.
    """
    effective_ttl = ttl if ttl is not None else _DEFAULT_CHALLENGE_TTL

    # AUTH-06: expired challenges are never consumed, so drop a bounded batch
    # of them on every insert — the table cannot grow without limit.
    await conn.execute(
        "DELETE FROM webauthn_challenges WHERE ctid = ANY(ARRAY("
        "SELECT ctid FROM webauthn_challenges WHERE expires_at < now() LIMIT $1))",
        _CLEANUP_BATCH)

    await conn.execute(
        """
        INSERT INTO webauthn_challenges (user_id, purpose, challenge, expires_at)
        VALUES ($1::uuid, $2, $3, now() + $4::interval)
        """,
        None if user_id is None else str(user_id),
        kind,
        challenge,
        effective_ttl,
    )


async def consume_challenge(
    conn: asyncpg.Connection,
    *,
    user_id: str | None,
    purpose: str,
    challenge: str,
) -> str | None:
    """
    Atomically consume a WebAuthn challenge, scoped by user_id and purpose.

    Uses DELETE … RETURNING so the row is deleted and returned in a single
    statement — this guarantees single-use under concurrent requests (AUTH-4
    fix: no TOCTOU between existence check and deletion).

    The WHERE clause enforces:
    - user_id must match (prevents cross-user challenge replay).
    - purpose must match (prevents cross-purpose replay, e.g. 'register' ≠ 'login').
    - challenge text must match exactly.
    - expires_at > now() (expired challenges are ignored).

    Returns:
        The challenge string if found, scoped correctly, and not expired; None otherwise.

    Args:
        conn:      asyncpg connection.
        user_id:   UUID str of the user who owns the challenge.
        purpose:   Expected purpose tag: 'register' | 'login' | 'stepup:<action>'.
        challenge: The challenge string to consume.
    """
    # IS NOT DISTINCT FROM treats NULL = NULL as true, so a usernameless login
    # challenge (user_id NULL) is consumable by passing user_id=None, while a
    # real user_id still matches exactly (identical to `=` for non-NULL).
    row = await conn.fetchrow(
        """
        DELETE FROM webauthn_challenges
         WHERE user_id IS NOT DISTINCT FROM $1::uuid
           AND purpose = $2
           AND challenge = $3
           AND expires_at > now()
        RETURNING challenge
        """,
        None if user_id is None else str(user_id),
        purpose,
        challenge,
    )
    if row is None:
        return None
    return row["challenge"]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _row_to_dict(row: asyncpg.Record) -> dict[str, Any]:
    """Convert an asyncpg Record to a plain dict, normalising UUID columns."""
    result: dict[str, Any] = dict(row)
    for key in ("id", "user_id"):
        if key in result and result[key] is not None:
            result[key] = str(result[key])
    if "transports" in result and result["transports"] is not None:
        result["transports"] = list(result["transports"])
    return result
