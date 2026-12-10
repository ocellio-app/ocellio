"""
ocellio.auth.routes — FastAPI APIRouter for /auth/me and POST /auth/tokens.

Routes
------
GET  /auth/me
    Returns the resolved scope (permission, contexts, kinds) for the bearer
    token supplied in the Authorization header.  Does NOT expose identity
    fields (user_id, token_hash).  Raises 401 if not authenticated.

POST /auth/tokens
    Admin-only.  Mints a new pt_ personal token with the requested scope
    (canonicalized) and returns the plaintext token exactly once, together
    with the scope hints.  Raises 403 if the caller is not admin; 401 if not
    authenticated at all; 422 for a blank scope entry.

Locked auth contracts:
- resolve_scope dependency: uses get_pool to acquire an asyncpg pool; tests
  can override get_pool via app.dependency_overrides.
- Only the SHA-256 hash is stored; the plaintext is returned once and discarded.
- The minted token is created under the admin caller's user_id.
- permission must be 'read' | 'write' | 'admin' — enforced by Pydantic.
- Non-admin callers (write or read scope) get HTTP 403.
- Unauthenticated callers get HTTP 401 (propagated from resolve_scope).
"""
from __future__ import annotations

from typing import Annotated, Literal

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.bootstrap import is_reserved_label
from ocellio.auth.resolve import resolve_scope
from ocellio.auth.scope import AuthContext, Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.client_ip import real_client_ip
from ocellio.db.deps import get_pool

router = APIRouter(prefix="/auth", tags=["auth"])



# ---------------------------------------------------------------------------
# Resolve-scope FastAPI dependency that wires the pool
# ---------------------------------------------------------------------------


async def _resolved_auth(
    request: Request,
    pool: asyncpg.Pool = Depends(get_pool),
) -> AuthContext:
    """FastAPI dependency: resolves the Bearer token using the injected pool."""
    return await resolve_scope(request, pool)


# ---------------------------------------------------------------------------
# GET /auth/me
# ---------------------------------------------------------------------------


class ScopeResponse(BaseModel):
    """Scope-only response body — no identity fields exposed."""

    permission: str
    contexts: list[str] | None
    kinds: list[str] | None


@router.get("/me", response_model=ScopeResponse)
async def auth_me(
    auth: Annotated[AuthContext, Depends(_resolved_auth)],
) -> ScopeResponse:
    """
    Return the resolved scope for the current bearer token.

    Response contains only scope fields (permission, contexts, kinds).
    Identity fields (user_id, token_hash) are intentionally omitted.

    Raises 401 if the Authorization header is absent or the token is invalid.
    """
    return ScopeResponse(
        permission=auth.scope.permission,
        contexts=auth.scope.contexts,
        kinds=auth.scope.kinds,
    )


# ---------------------------------------------------------------------------
# POST /auth/tokens
# ---------------------------------------------------------------------------


class MintTokenRequest(BaseModel):
    """Request body for minting a new personal token."""

    permission: Literal["read", "write", "admin"]
    contexts: list[str] | None = None
    kinds: list[str] | None = None
    label: str | None = None

    model_config = {"extra": "forbid"}


class ScopeHint(BaseModel):
    """One resolve hint for a requested scope value (ADR 2026-07-02, F040).

    kind: 'auto_mapped' (stored as the canonical *suggestion*), 'near_match'
    (stored verbatim; *suggestion* is a similar known value) or 'new_value'
    (stored verbatim; no such context/kind exists yet)."""

    field: str
    surface: str
    kind: Literal["auto_mapped", "near_match", "new_value"]
    suggestion: str | None = None


class MintTokenResponse(BaseModel):
    """Response body — the plaintext token, returned exactly once, plus the
    scope hints (additive: clients that only read ``token`` are unaffected)."""

    token: str
    hints: list[ScopeHint] = []


@router.post(
    "/tokens",
    response_model=MintTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def mint_token(
    body: MintTokenRequest,
    request: Request,
    auth: Annotated[AuthContext, Depends(_resolved_auth)],
    pool: asyncpg.Pool = Depends(get_pool),
) -> MintTokenResponse:
    """
    Mint a new personal (pt_) token.

    Admin-only: callers with write or read permission receive HTTP 403, and so
    does an admin token limited to contexts or kinds (detail restricted_token).
    Unauthenticated callers receive HTTP 401 (raised by the resolve dependency).

    The minted token is created under the admin caller's user_id.  Only the
    SHA-256 hash is stored; the plaintext is returned once in the response body
    and never persisted.

    Body fields:
      permission  (required) — 'read' | 'write' | 'admin'
      contexts    (optional) — list of context strings; null = unrestricted
      kinds       (optional) — list of kind strings; null = unrestricted
      label       (optional) — human-readable label for the token row

    contexts/kinds are stored canonicalized (create_personal_token); the
    response lists what was mapped or is unknown. A blank entry → HTTP 422.
    """
    # Enforce admin-only
    if not auth.scope.is_admin():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="admin_required",
        )
    # a48 (review): an admin token limited to contexts/kinds must not mint a
    # token beyond its own limit — that minted token could open the web.
    if auth.scope.contexts or auth.scope.kinds:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="restricted_token",
        )

    # a50: the admin sign-in label belongs to the env admin token alone.
    if is_reserved_label(body.label):
        raise HTTPException(status_code=422, detail="label_reserved")

    # Generate a fresh pt_ token; only store the hash
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)

    scope = Scope(
        permission=body.permission,  # type: ignore[arg-type]
        contexts=body.contexts,
        kinds=body.kinds,
    )

    try:
        async with pool.acquire() as conn:
            row = await create_personal_token(
                conn,
                user_id=auth.user_id,
                token_hash=token_hash,
                scope=scope,
                label=body.label,
            )
    except InvalidScopeValue as exc:
        # Literal 422: the named constant was renamed across Starlette versions
        # (…_ENTITY is deprecated, …_CONTENT is missing in older pins).
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # a50: the API mint is audited like the web form — a leaked admin bearer
    # minting itself a successor must leave a trace (incident 06ace4e0).
    await emit_auth_event(pool, event_type="token_issued", user_id=auth.user_id,
                          ip=real_client_ip(request),
                          user_agent=request.headers.get("user-agent"), source="api",
                          detail={"token_id": row["id"], "label": body.label,
                                  "permission": body.permission,
                                  "caller_token_kind": auth.token_kind})

    return MintTokenResponse(
        token=plaintext,
        hints=[ScopeHint(**h) for h in row["scope_hints"]],
    )
