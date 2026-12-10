"""
ocellio.auth.oauth — OAuth2/PKCE repository layer (S2-C-2).

Public functions (the "oauth repo"):

  register_client(conn, *, client_name, redirect_uris) -> dict
      DCR (RFC 7591): creates a PUBLIC client (token_endpoint_auth_method='none').
      Returns the full client row dict.

  create_auth_code(conn, *, client_id, user_id, redirect_uri, code_challenge,
                   scope, resource) -> (plaintext, code_hash)
      Issues a one-time auth code (10-min TTL).  Stores sha256(code_),
      code_challenge (S256), all scope fields, and the resource indicator.

  consume_auth_code(conn, plaintext_code) -> dict | None
      Atomic one-time consume: UPDATE ... WHERE consumed_at IS NULL AND
      expires_at > now() RETURNING.  Returns the row or None on any miss.

  create_access_token(conn, *, client_id, user_id, scope, resource)
      -> (plaintext, row_dict)
      Issues a short-lived (1h) ot_ access token.  Persists scope_permission,
      scope_contexts, scope_kinds verbatim (AUTH-1 fix).  Never admin.

  create_refresh_token(conn, *, client_id, user_id, scope, resource)
      -> (plaintext, row_dict)
      Issues a long-lived (30d) or_ refresh token.

  find_active_access_token(conn, plaintext) -> dict | None
      Atomic lookup + last_used_at touch for an ot_ token.  Checks user.is_active.
      Returns None for unknown/revoked/expired/inactive-user.

  rotate_refresh(conn, *, refresh_token, client_id, resource)
      -> (new_access_plaintext, new_refresh_plaintext, at_row, rt_row) | None
      Atomically revokes the old refresh token and issues new ot_ + or_ tokens.
      Returns None for unknown/revoked/expired/wrong-client/wrong-resource.

Locked auth contracts:
- PKCE S256 ONLY: plain method rejected everywhere it is checked.
- Only sha256 hex digests are stored (hash_token).  Plaintexts returned once.
- Token prefixes: ot_ (access), or_ (refresh), code_ (auth code), client_ (client_id).
- OAuth access tokens are NEVER scope_permission='admin' — DB CHECK + Python guard.
- consume_auth_code: single UPDATE...RETURNING for race-free one-time consume.
- rotate_refresh: atomic UPDATE...RETURNING on the old token, then insert new pair.
- Resource binding (RFC 8707): client_id + resource checked in rotate_refresh.
- All UUID columns cast to str in returned dicts.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import asyncpg

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.effective import principal_usable
from ocellio.auth.scope import Scope
from ocellio.settings import settings
from ocellio.auth.tokens import (
    _base62_body,
    generate_oauth_access_token,
    generate_oauth_refresh_token,
    hash_token,
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _row_to_dict(row: asyncpg.Record | None) -> dict[str, Any] | None:
    """Convert asyncpg Record to plain dict; cast UUID columns to str."""
    if row is None:
        return None
    result: dict[str, Any] = dict(row)
    for key in ("id", "user_id", "client_id", "superseded_by", "granted_by"):
        if key in result and result[key] is not None:
            result[key] = str(result[key])
    return result


def _normalize_scope_row(row: asyncpg.Record | None) -> dict[str, Any] | None:
    """Normalize a row that contains scope_contexts/scope_kinds arrays."""
    d = _row_to_dict(row)
    if d is None:
        return None
    for key in ("scope_contexts", "scope_kinds", "redirect_uris", "grant_types", "response_types"):
        if key in d and d[key] is not None:
            d[key] = list(d[key])
    return d


# ---------------------------------------------------------------------------
# register_client
# ---------------------------------------------------------------------------


async def register_client(
    conn: asyncpg.Connection,
    *,
    client_name: str,
    redirect_uris: list[str],
) -> dict[str, Any]:
    """
    DCR (RFC 7591): register a new PUBLIC OAuth client.

    - token_endpoint_auth_method is always 'none' (no client secret).
    - client_id is generated as 'client_' + 32 base62 chars.
    - redirect_uris, grant_types, response_types stored as text arrays.

    Returns a dict of all oauth_clients columns.
    """
    client_id = f"client_{_base62_body(32)}"
    row = await conn.fetchrow(
        """
        INSERT INTO oauth_clients
            (client_id, client_name, redirect_uris,
             grant_types, response_types, token_endpoint_auth_method)
        VALUES ($1, $2, $3,
                '{"authorization_code","refresh_token"}',
                '{"code"}',
                'none')
        RETURNING id, client_id, client_name, redirect_uris,
                  grant_types, response_types, token_endpoint_auth_method,
                  created_at
        """,
        client_id,
        client_name,
        redirect_uris,
    )
    return _normalize_scope_row(row)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# create_auth_code
# ---------------------------------------------------------------------------


async def create_auth_code(
    conn: asyncpg.Connection,
    *,
    client_id: str,
    user_id: str,
    redirect_uri: str,
    code_challenge: str,
    scope: Scope,
    resource: str,
    ttl_minutes: int = 10,
    granted_by: str | None = None,
    skill_writes: bool = False,
) -> tuple[str, str]:
    """
    Issue a one-time authorization code (default 10-minute TTL).

    Stores:
      - sha256(plaintext_code) as code_hash — plaintext never persisted.
      - code_challenge (S256 base64url, no padding).
      - scope_permission, scope_contexts, scope_kinds from the consent form.
      - resource indicator (RFC 8707).
      - granted_by: the human who consented when user_id is their agent
        (AO4); None when the human acts as themselves.
      - skill_writes: the consent tick "Allow changing skills" (AUTH-04).

    Returns (plaintext_code, code_hash).
    """
    plaintext = f"code_{_base62_body(32)}"
    code_hash = hash_token(plaintext)

    await conn.execute(
        f"""
        INSERT INTO oauth_auth_codes
            (code_hash, client_id, user_id, redirect_uri,
             code_challenge, scope_permission, scope_contexts, scope_kinds,
             resource, granted_by, skill_writes, expires_at)
        VALUES ($1,
                $2::uuid,
                $3::uuid,
                $4, $5, $6, $7, $8, $9, $10::uuid, $11,
                now() + INTERVAL '{ttl_minutes} minutes')
        """,
        code_hash,
        client_id,
        user_id,
        redirect_uri,
        code_challenge,
        scope.permission,
        scope.contexts,
        scope.kinds,
        resource,
        granted_by,
        skill_writes,
    )
    return plaintext, code_hash


# ---------------------------------------------------------------------------
# consume_auth_code
# ---------------------------------------------------------------------------


async def consume_auth_code(
    conn: asyncpg.Connection,
    plaintext_code: str,
) -> dict[str, Any] | None:
    """
    Atomically consume a one-time authorization code.

    Uses a single UPDATE ... WHERE consumed_at IS NULL AND expires_at > now()
    RETURNING statement to guarantee race-free one-time use (AUTH-4 fix).

    Returns the full row dict (including scope fields) on success, or None if
    the code is unknown, already consumed, or expired.
    """
    code_hash = hash_token(plaintext_code)
    row = await conn.fetchrow(
        """
        UPDATE oauth_auth_codes
           SET consumed_at = now()
         WHERE code_hash = $1
           AND consumed_at IS NULL
           AND expires_at > now()
        RETURNING id, code_hash, client_id, user_id, redirect_uri,
                  code_challenge, scope_permission, scope_contexts, scope_kinds,
                  resource, granted_by, skill_writes, created_at, expires_at, consumed_at
        """,
        code_hash,
    )
    return _normalize_scope_row(row)


# ---------------------------------------------------------------------------
# create_access_token
# ---------------------------------------------------------------------------


async def create_access_token(
    conn: asyncpg.Connection,
    *,
    client_id: str,
    user_id: str,
    scope: Scope,
    resource: str,
    granted_by: str | None = None,
    skill_writes: bool = False,
) -> tuple[str, dict[str, Any]]:
    """
    Issue a short-lived (1h) OAuth access token (ot_ prefix).

    AUTH-1 fix: scope_permission, scope_contexts, scope_kinds are stored
    verbatim — no defaulting to admin, no unscoped path.
    OAuth access tokens NEVER have scope_permission='admin' (DB CHECK constraint
    + the scope.permission passed here must come from consent, not user.is_admin).

    Returns (plaintext_token, row_dict).  Only the hash is stored.
    """
    plaintext = generate_oauth_access_token()
    token_hash = hash_token(plaintext)

    row = await conn.fetchrow(
        """
        INSERT INTO oauth_access_tokens
            (token_hash, client_id, user_id,
             scope_permission, scope_contexts, scope_kinds, resource, granted_by,
             skill_writes)
        VALUES ($1, $2::uuid, $3::uuid, $4, $5, $6, $7, $8::uuid, $9)
        RETURNING id, token_hash, client_id, user_id,
                  scope_permission, scope_contexts, scope_kinds, resource,
                  granted_by, skill_writes, created_at, expires_at, revoked_at,
                  last_used_at
        """,
        token_hash,
        client_id,
        user_id,
        scope.permission,
        scope.contexts,
        scope.kinds,
        resource,
        granted_by,
        skill_writes,
    )
    return plaintext, _normalize_scope_row(row)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# create_refresh_token
# ---------------------------------------------------------------------------


async def create_refresh_token(
    conn: asyncpg.Connection,
    *,
    client_id: str,
    user_id: str,
    scope: Scope,
    resource: str,
    superseded_by: str | None = None,
    granted_by: str | None = None,
    chain_started_at: datetime | None = None,
    skill_writes: bool = False,
) -> tuple[str, dict[str, Any]]:
    """
    Issue a long-lived (30d) OAuth refresh token (or_ prefix).

    scope_permission, scope_contexts, scope_kinds mirror the access token row.
    superseded_by: optional UUID of the new refresh token that replaced this one
    (used during rotation to record the chain).

    Returns (plaintext_token, row_dict).  Only the hash is stored.
    """
    plaintext = generate_oauth_refresh_token()
    token_hash = hash_token(plaintext)

    row = await conn.fetchrow(
        """
        INSERT INTO oauth_refresh_tokens
            (token_hash, client_id, user_id,
             scope_permission, scope_contexts, scope_kinds, resource, granted_by,
             chain_started_at, expires_at, skill_writes)
        VALUES ($1, $2::uuid, $3::uuid, $4, $5, $6, $7, $8::uuid,
                coalesce($9::timestamptz, now()),
                least(now() + INTERVAL '30 days',
                      coalesce($9::timestamptz, now()) + make_interval(days => $10)),
                $11)
        RETURNING id, token_hash, client_id, user_id,
                  scope_permission, scope_contexts, scope_kinds, resource,
                  granted_by, created_at, expires_at, revoked_at, superseded_by,
                  chain_started_at, skill_writes
        """,
        token_hash,
        client_id,
        user_id,
        scope.permission,
        scope.contexts,
        scope.kinds,
        resource,
        granted_by,
        chain_started_at,
        settings.oauth_refresh_chain_max_days,
        skill_writes,
    )
    return plaintext, _normalize_scope_row(row)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# find_active_access_token
# ---------------------------------------------------------------------------


async def find_active_access_token(
    conn: asyncpg.Connection,
    plaintext: str,
) -> dict[str, Any] | None:
    """
    Atomic lookup + last_used_at touch for an ot_ OAuth access token.

    Active criteria (enforced in WHERE clause):
      - revoked_at IS NULL
      - expires_at > now()
      - users.is_active = true (deactivated users' tokens rejected)

    AUTH-1 fix: returns the persisted scope columns (scope_permission,
    scope_contexts, scope_kinds) so the caller builds Scope from those columns.
    There is NO admin-default and NO unscoped path.

    Returns the full row dict on success (with last_used_at already updated),
    or None for unknown / revoked / expired / inactive-user tokens.
    """
    token_hash = hash_token(plaintext)
    row = await conn.fetchrow(
        """
        UPDATE oauth_access_tokens oat
           SET last_used_at = now()
         WHERE oat.token_hash = $1
           AND oat.revoked_at IS NULL
           AND oat.expires_at > now()
           AND EXISTS (
               SELECT 1 FROM users u
               WHERE u.id = oat.user_id AND u.is_active
           )
        RETURNING oat.id, oat.token_hash, oat.client_id, oat.user_id,
                  oat.scope_permission, oat.scope_contexts, oat.scope_kinds,
                  oat.resource, oat.created_at, oat.expires_at,
                  oat.revoked_at, oat.last_used_at
        """,
        token_hash,
    )
    return _normalize_scope_row(row)


# ---------------------------------------------------------------------------
# Refresh-token reuse detection (OAuth 2.0 Security BCP §4.13.2)
# ---------------------------------------------------------------------------


async def _handle_refresh_reuse(
    conn: asyncpg.Connection,
    token_hash: str,
) -> None:
    """Detect and respond to refresh-token reuse.

    Called from rotate_refresh when the atomic single-use revoke (Step 1) matched
    0 rows. That happens for several reasons — unknown token, expired token, wrong
    client/resource, OR a token that was already revoked. Only the last case is
    reuse: a refresh token that was previously rotated (and therefore single-use
    exhausted) is being presented again, which per BCP §4.13.2 indicates the token
    was likely stolen. In that case the whole token *family* must die:

      * every still-live refresh token reachable by following superseded_by
        forward from the reused token (the rotation chain — this is the descendant
        the legitimate client or the attacker rotated to), and
      * every live access token for the same (user, client). Access tokens carry
        no back-reference to the refresh row that minted them, so the family's
        access tokens are scoped by owner + client, exactly like
        revoke_client_for_user.

    An 'oauth_refresh_reuse' auth_event (outcome=failure) is recorded on the same
    connection/transaction so the audit record is atomic with the revocation.

    A genuinely-unknown token, or a still-live token rejected only for a
    client/resource mismatch (revoked_at IS NULL), is a deliberate no-op — this
    must never let an attacker grief a victim by getting their *live* token family
    revoked via a wrong-client request.
    """
    reused = await conn.fetchrow(
        """
        SELECT id, client_id, user_id
          FROM oauth_refresh_tokens
         WHERE token_hash = $1
           AND revoked_at IS NOT NULL
        """,
        token_hash,
    )
    if reused is None:
        return  # unknown token, or live token rejected for wrong client/resource

    reused_id = str(reused["id"])
    client_uuid = str(reused["client_id"])
    user_uuid = str(reused["user_id"])

    # Revoke every still-live refresh token in the forward superseded_by chain.
    await conn.execute(
        """
        WITH RECURSIVE family AS (
            SELECT id, superseded_by
              FROM oauth_refresh_tokens
             WHERE id = $1::uuid
            UNION ALL
            SELECT rt.id, rt.superseded_by
              FROM oauth_refresh_tokens rt
              JOIN family f ON rt.id = f.superseded_by
        )
        UPDATE oauth_refresh_tokens
           SET revoked_at = now()
         WHERE id IN (SELECT id FROM family)
           AND revoked_at IS NULL
        """,
        reused_id,
    )

    # Revoke all live access tokens for the family owner + client (no per-token
    # link exists between access and refresh rows), mirroring revoke_client_for_user.
    await conn.execute(
        """
        UPDATE oauth_access_tokens
           SET revoked_at = now()
         WHERE client_id = $1::uuid
           AND user_id = $2::uuid
           AND revoked_at IS NULL
        """,
        client_uuid,
        user_uuid,
    )

    # Audit the reuse in the same transaction as the revocation.
    await record_auth_event(
        conn,
        event_type="oauth_refresh_reuse",
        user_id=user_uuid,
        source="oauth",
        outcome="failure",
        detail={
            "reused_refresh_token_id": reused_id,
            "client_id": client_uuid,
            "action": "revoked_token_family",
        },
    )


# ---------------------------------------------------------------------------
# rotate_refresh
# ---------------------------------------------------------------------------


async def rotate_refresh(
    conn: asyncpg.Connection,
    *,
    refresh_token: str,
    client_id: str,
    resource: str,
) -> tuple[str, str, dict[str, Any], dict[str, Any]] | None:
    """
    Atomically rotate an OAuth refresh token.

    Steps (all in one logical operation using the same connection):
    1. Atomically revoke the old refresh token:
         UPDATE oauth_refresh_tokens SET revoked_at = now()
         WHERE token_hash = $hash
           AND revoked_at IS NULL
           AND expires_at > now()
           AND client_id = $client_id::uuid
           AND resource = $resource
         RETURNING *
       Zero rows → invalid/expired/already-used/wrong-client/wrong-resource → return None.
       Before returning None on zero rows, _handle_refresh_reuse runs: if the token
       is KNOWN but already revoked (reuse of a rotated token, OAuth 2.0 Security
       BCP §4.13.2) it revokes the entire token family (chain refresh tokens + the
       grant's access tokens) and records an oauth_refresh_reuse auth_event.

    2. Issue a new ot_ access token with the same scope fields.
    3. Issue a new or_ refresh token with the same scope fields.

    Returns (new_access_plaintext, new_refresh_plaintext, at_row, rt_row) on
    success, or None on any failure.

    Resource binding (RFC 8707): client_id AND resource must match the stored row.
    Refresh rotation: the old token is revoked in the same atomic UPDATE before
    the new tokens are created — reuse of the old token is impossible.
    """
    token_hash = hash_token(refresh_token)

    # All steps wrapped in a single transaction (FIX D: atomicity — partial failure rolls back)
    async with conn.transaction():
        # Step 1: atomic revoke + RETURNING
        old_row = await conn.fetchrow(
            """
            UPDATE oauth_refresh_tokens
               SET revoked_at = now()
             WHERE token_hash = $1
               AND revoked_at IS NULL
               AND expires_at > now()
               AND client_id = $2::uuid
               AND resource = $3
            RETURNING id, client_id, user_id,
                      scope_permission, scope_contexts, scope_kinds, resource,
                      granted_by, skill_writes,
                      coalesce(chain_started_at, created_at) AS chain_started_at
            """,
            token_hash,
            client_id,
            resource,
        )
        if old_row is None:
            # Step 1a: reuse detection (OAuth 2.0 Security BCP §4.13.2). The atomic
            # single-use revoke matched 0 rows. If that is because the presented
            # token is KNOWN but ALREADY REVOKED, a previously-rotated refresh
            # token is being replayed — a strong theft signal — so revoke the whole
            # token family (live descendant refresh tokens + the grant's access
            # tokens) and audit it. Genuinely-unknown / still-live (wrong
            # client/resource) tokens are a no-op. The grant still fails (None).
            await _handle_refresh_reuse(conn, token_hash)
            return None

        old = _normalize_scope_row(old_row)
        assert old is not None  # guaranteed by the check above
        old_id: str = old["id"]

        # AO4: an inactive principal, or an agent whose owner is inactive,
        # gets no new tokens. The old refresh token stays revoked.
        if not await principal_usable(conn, old["user_id"]):
            return None

        # AUTH-03: the chain has an absolute end; past it the app needs a new
        # consent (the old refresh token stays revoked).
        chain_started_at = old_row["chain_started_at"]
        if await conn.fetchval(
                "SELECT $1::timestamptz + make_interval(days => $2) <= now()",
                chain_started_at, settings.oauth_refresh_chain_max_days):
            return None

        scope = Scope(
            permission=old["scope_permission"],
            contexts=list(old["scope_contexts"]) if old["scope_contexts"] else None,
            kinds=list(old["scope_kinds"]) if old["scope_kinds"] else None,
        )
        stored_resource: str = old["resource"]
        stored_client_id: str = old["client_id"]

        # Step 2: issue new access token
        new_access_plaintext, at_row = await create_access_token(
            conn,
            client_id=stored_client_id,
            user_id=old["user_id"],
            scope=scope,
            resource=stored_resource,
            granted_by=old["granted_by"],
            skill_writes=old_row["skill_writes"],   # AUTH-04: a refresh keeps the tick
        )

        # Step 3: issue new refresh token
        new_refresh_plaintext, rt_row = await create_refresh_token(
            conn,
            client_id=stored_client_id,
            user_id=old["user_id"],
            scope=scope,
            resource=stored_resource,
            granted_by=old["granted_by"],
            chain_started_at=chain_started_at,
            skill_writes=old_row["skill_writes"],
        )

        # Step 4: record the rotation chain — set superseded_by on the old token (FIX D)
        new_rt_id: str = rt_row["id"]
        await conn.execute(
            """
            UPDATE oauth_refresh_tokens
               SET superseded_by = $1::uuid
             WHERE id = $2::uuid
            """,
            new_rt_id,
            old_id,
        )

    return new_access_plaintext, new_refresh_plaintext, at_row, rt_row
