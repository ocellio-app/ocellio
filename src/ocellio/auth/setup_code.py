"""ocellio.auth.setup_code — the first admin without an env token (self-hosting).

Task 06b09312-1057, owner 2026-11-28: "setup code in the log". A fresh instance
with no OCELLIO_ADMIN_TOKEN_HASH creates a one-time setup code at startup and
prints it to the container log (`docker compose logs app`). /bootstrap takes
it once; the first passkey closes the setup and revokes the code.

- The code is a personal token of the bootstrap admin with the label
  ``setup-code``, valid for SETUP_TTL_HOURS. It never works as a bearer for
  /mcp or the API (auth.resolve), only for /bootstrap/session.
- Every start while the setup is open re-keys it: a new code in the log, the
  old one stops working — a restart never leaves an instance without a way in.
- With OCELLIO_ADMIN_TOKEN_HASH set, or once an admin has a passkey, nothing
  happens.
"""
from __future__ import annotations

import asyncpg

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.settings import settings

SETUP_LABEL = "setup-code"
SETUP_TTL_HOURS = 24

_ADMIN_HAS_PASSKEY = """SELECT EXISTS (SELECT 1 FROM passkeys p JOIN users u
                         ON u.id = p.user_id WHERE u.is_admin)"""


async def ensure_setup_code(pool: asyncpg.Pool) -> str | None:
    """The plaintext of a fresh setup code, or None when none is needed."""
    if settings.admin_token_hash:
        return None
    async with pool.acquire() as conn:
        if await conn.fetchval(_ADMIN_HAS_PASSKEY):
            return None
        users = await conn.fetchval("SELECT count(*) FROM users")
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    if users == 0:
        await ensure_admin(pool, token_hash)
    async with pool.acquire() as conn:
        if users == 0:
            row_id = await conn.fetchval(
                "SELECT id FROM personal_tokens WHERE token_hash = $1", token_hash)
        else:
            # Users exist but no admin passkey yet: the setup started here
            # before. Without a setup-code row it was set up some other way.
            row_id = await conn.fetchval(
                "SELECT id FROM personal_tokens WHERE label = $1 "
                "ORDER BY created_at, id LIMIT 1", SETUP_LABEL)
        if row_id is None:
            return None
        await conn.execute(
            """UPDATE personal_tokens
                  SET label = $2, token_hash = $3, revoked_at = NULL, last_used_at = NULL,
                      expires_at = now() + make_interval(hours => $4)
                WHERE id = $1""",
            row_id, SETUP_LABEL, token_hash, SETUP_TTL_HOURS)
    return plaintext


async def revoke_setup_codes(conn: asyncpg.Connection) -> None:
    """The first passkey closes the setup: no setup code works any longer."""
    await conn.execute(
        "UPDATE personal_tokens SET revoked_at = now() "
        "WHERE label = $1 AND revoked_at IS NULL", SETUP_LABEL)
