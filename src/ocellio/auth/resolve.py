"""
ocellio.auth.resolve — token resolution to AuthContext.

Two public entry points:

  resolve_scope_from_token(conn, token) -> AuthContext | None
      Low-level resolver.  Takes an existing asyncpg connection.
      Handles pt_ personal tokens and ot_ OAuth access tokens; returns None
      for any unknown/revoked/expired token or for an unrecognised prefix.
      S2-D will call this directly.

  resolve_scope(request, pool) -> AuthContext          [FastAPI dependency]
      Extracts the Bearer token from the Authorization header, acquires a
      connection, calls the low-level resolver, and raises HTTPException(401)
      if the result is None.  No fallback chain (AUTH-2 fix).

Locked auth contracts:
- pt_ path: sha256-hash the token, look up an *active* personal_tokens row
  (revoked_at IS NULL AND expires_at IS NULL OR expires_at > now() AND
  users.is_active), atomic UPDATE last_used_at in a single statement (AUTH-4).
- ot_ path: sha256-hash the token, call find_active_access_token (oauth.py)
  which atomically UPDATE last_used_at; build Scope from persisted
  scope_permission/scope_contexts/scope_kinds columns (AUTH-1 fix: no default,
  no unscoped path).  ot_ tokens also verify owning user is_active.
  token_kind='ot', actor_id=user_id.
- AuthContext.actor_id == AuthContext.user_id for both pt_ and ot_ tokens.
- Any unrecognised/expired/revoked token → None (low-level) / 401 (FastAPI dep).
- Only hashes touch the DB; plaintext tokens are never stored.
"""
from __future__ import annotations

import hmac
import logging

import asyncpg
from fastapi import HTTPException, Request

from ocellio.auth import credential, issuer
from ocellio.auth.effective import (
    PRINCIPAL_SQL,
    EffectiveDenied,
    effective_scope,
    split_principal_row,
)
from ocellio.auth.oauth import find_active_access_token
from ocellio.auth.scope import AuthContext, Scope
from ocellio.auth.tokens import hash_token
from ocellio.auth.users import find_active_personal_token_by_hash
from ocellio.settings import settings

SETUP_LABEL = "setup-code"   # auth.setup_code.SETUP_LABEL (no import: cycle)

log = logging.getLogger("ocellio.auth.resolve")


async def _clamp(conn: asyncpg.Connection, token_scope: Scope,
                 user_id: str) -> tuple[Scope, str] | None:
    """AO2: clamp the stored token scope to principal and owner
    (auth.effective). None if the user row is gone; raises EffectiveDenied
    (owner_inactive → 401, scope_empty → 403) — callers map the code."""
    row = await conn.fetchrow(PRINCIPAL_SQL, user_id)
    if row is None:
        return None
    principal, owner = split_principal_row(row)
    try:
        return effective_scope(token_scope, principal, owner), principal["principal_type"]
    except EffectiveDenied as exc:
        log.info("credential of %s denied: %s", user_id, exc.code)
        raise


async def resolve_scope_from_token(
    conn: asyncpg.Connection,
    token: str,
    *,
    allow_env_admin: bool = False,
) -> AuthContext | None:
    """
    Resolve a plaintext token string to an AuthContext.

    Handles:
      - pt_ personal tokens: hash → look up active personal_tokens row →
        build Scope + AuthContext.
      - ot_ OAuth access tokens: hash → look up active oauth_access_tokens row
        (via find_active_access_token which also checks user.is_active) →
        build Scope from persisted scope columns (AUTH-1 fix).

    Returns None for:
      - Unrecognised prefix (not pt_ or ot_). Credentials of an identity
        issuer are resolved by resolve_bearer (pool level, koseki S1-07).
      - Token not found / revoked / expired / inactive user.
      - The env admin token (OCELLIO_ADMIN_TOKEN): it is the emergency key
        for /admin/* and never a bearer for /mcp or the API (task 06ad32b8-f988,
        owner 2026-11-27 "emergency key only"). Only /bootstrap/session passes
        allow_env_admin=True — that is where the first admin sets up.
    """
    if token.startswith("pt_"):
        token_hash = hash_token(token)
        if (not allow_env_admin and settings.admin_token_hash
                and hmac.compare_digest(token_hash, settings.admin_token_hash)):
            return None
        row = await find_active_personal_token_by_hash(conn, token_hash)
        if row is None:
            return None
        # Self-hosting setup code (auth.setup_code): /bootstrap/session only.
        if row["label"] == SETUP_LABEL and not allow_env_admin:
            return None

        scope = Scope(
            permission=row["scope_permission"],
            contexts=list(row["scope_contexts"]) if row["scope_contexts"] is not None else None,
            kinds=list(row["scope_kinds"]) if row["scope_kinds"] is not None else None,
        )
        user_id = str(row["user_id"])
        clamped = await _clamp(conn, scope, user_id)
        if clamped is None:
            return None
        scope, principal_type = clamped
        credential.set_current(user_id, "pt", str(row["id"]))
        return AuthContext(
            scope=scope,
            user_id=user_id,
            actor_id=user_id,   # pt_ tokens: actor == user
            token_kind="pt",
            principal_type=principal_type,
            token_id=str(row["id"]),
        )

    if token.startswith("ot_"):
        row = await find_active_access_token(conn, token)
        if row is None:
            return None

        # AUTH-1 fix: Scope is built exclusively from the persisted columns.
        # There is NO admin-default and NO unscoped path — an OAuth token's
        # Scope is exactly what was granted at consent.
        scope = Scope(
            permission=row["scope_permission"],
            contexts=list(row["scope_contexts"]) if row["scope_contexts"] is not None else None,
            kinds=list(row["scope_kinds"]) if row["scope_kinds"] is not None else None,
        )
        user_id = str(row["user_id"])
        clamped = await _clamp(conn, scope, user_id)
        if clamped is None:
            return None
        scope, principal_type = clamped
        credential.set_current(user_id, "ot", str(row["id"]))
        return AuthContext(
            scope=scope,
            user_id=user_id,
            actor_id=user_id,   # ot_ tokens: actor == user
            token_kind="ot",
            principal_type=principal_type,
            token_id=str(row["id"]),
            client_id=str(row["client_id"]),
        )

    return None


async def resolve_bearer(pool: asyncpg.Pool, token: str, *,
                         log_cached: bool = True) -> AuthContext | None:
    """A bearer of /mcp or the API: an identity issuer's credential (koseki
    S1-07) when an issuer is configured and the token carries its prefix —
    asked without holding a database connection — else resolve_scope_from_token.
    Raises EffectiveDenied (IssuerDenied for issuer refusals)."""
    runtime = issuer.get_runtime()
    if runtime is not None and runtime.handles(token):
        from ocellio.auth.issuer_principal import resolve_issuer_bearer  # cycle via effective
        return await resolve_issuer_bearer(pool, runtime, token, log_cached=log_cached)
    async with pool.acquire() as conn:
        return await resolve_scope_from_token(conn, token)


async def resolve_scope(
    request: Request,
    pool: asyncpg.Pool,
) -> AuthContext:
    """
    FastAPI dependency: extract Bearer token and resolve to AuthContext.

    Raises HTTPException(401) if:
      - Authorization header is absent or not a Bearer scheme.
      - The token is unknown, revoked, or expired.
      - The token prefix is not recognised.

    AUTH-2 fix: there is no fallback chain.  Missing or invalid → 401.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing_or_invalid_credentials")

    token = auth_header[len("Bearer "):].strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing_or_invalid_credentials")

    try:
        auth = await resolve_bearer(pool, token)
    except EffectiveDenied as exc:
        from ocellio.auth.auth_events import emit
        await emit(pool, event_type="token_denied", actor="public", source="api",
                   outcome="failure", detail={"reason": exc.code})
        detail = f"{exc.code}: {exc.message}" if isinstance(exc, issuer.IssuerDenied) else exc.code
        raise HTTPException(status_code=exc.status, detail=detail) from exc

    if auth is None:
        raise HTTPException(status_code=401, detail="invalid_or_expired_token")

    return auth
