"""
ocellio.auth.issuer_principal — the local principal of an issuer agent
(koseki S1-07; ADR-AO 06aef45b; spec 06b0a85c §4 points 6 to 9).

- The pair (issuer, subject) is the identity: a principal is found by it,
  never by name. First contact creates an agent principal (ADR-AO) owned by
  the local person from OCELLIO_IDENTITY_OWNER_EMAIL, with the configured
  ceiling; the answer's "owner" field is never used for rights.
- The name is taken unchanged, also after a rename at the issuer, never with a
  suffix. ocellio does not keep names unique, so a conflict is a name held by
  an active ocellio account that did not come from an issuer (any case): the
  agent is refused with a message naming the conflict.
- Rights: effective_scope(configured ceiling, principal, owner) on every
  request, so the agent is never admin, a narrowed ceiling counts at once and
  a deactivated owner switches the agent off (E1, E4).
- Every decision lands in auth_events with the setup_id, never the token.
"""
from __future__ import annotations

import logging
import uuid

import asyncpg

from ocellio.auth import credential
from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.effective import (
    PRINCIPAL_SQL,
    EffectiveDenied,
    effective_scope,
    split_principal_row,
)
from ocellio.auth.issuer import Identity, IssuerDenied, IssuerRuntime, Verdict
from ocellio.auth.scope import AuthContext

TOKEN_KIND = "issuer"
log = logging.getLogger("ocellio.auth.issuer")


async def resolve_issuer_bearer(pool: asyncpg.Pool, runtime: IssuerRuntime, token: str, *,
                                log_cached: bool = True) -> AuthContext:
    """AuthContext for an issuer credential; raises IssuerDenied or
    EffectiveDenied, after logging the refusal. The issuer is asked before a
    database connection is taken: a slow issuer never holds the pool (review
    a116). log_cached=False skips the row for a cached acceptance where the
    caller logs every request anyway (MCP with audit_mcp_requests)."""
    try:
        verdict = await runtime.check(token)
    except IssuerDenied as exc:
        async with pool.acquire() as conn:
            await _log(conn, runtime, None, outcome="failure", reason=exc.code)
        raise
    async with pool.acquire() as conn:
        return await _authorize(conn, runtime, verdict, log_cached=log_cached)


async def _authorize(conn: asyncpg.Connection, runtime: IssuerRuntime, verdict: Verdict, *,
                     log_cached: bool) -> AuthContext:
    ident = verdict.identity
    try:
        user_id = await _principal(conn, runtime, ident)
        row = await conn.fetchrow(PRINCIPAL_SQL, user_id)
        principal, owner = split_principal_row(row)
        scope = effective_scope(runtime.config.ceiling, principal, owner)
    except EffectiveDenied as exc:
        await _log(conn, runtime, ident, outcome="failure", reason=exc.code)
        if isinstance(exc, IssuerDenied):
            exc.setup_id = ident.setup_id
        raise
    if verdict.via != "cache" or log_cached:
        await _log(conn, runtime, ident, outcome="success", via=verdict.via, user_id=user_id)
    credential.set_current(user_id, TOKEN_KIND, None)
    return AuthContext(scope=scope, user_id=user_id, actor_id=user_id,
                       token_kind=TOKEN_KIND, principal_type="agent",
                       setup_id=ident.setup_id)


async def _principal(conn: asyncpg.Connection, runtime: IssuerRuntime,
                     ident: Identity) -> str:
    row = await conn.fetchrow(
        "SELECT id, name FROM users WHERE issuer = $1 AND subject = $2",
        ident.issuer, ident.subject)
    if row is not None and row["name"] == ident.name:
        return str(row["id"])
    await _refuse_name_conflict(conn, ident)
    if row is not None:
        await _rename(conn, row, ident)
        return str(row["id"])
    return await _create(conn, runtime, ident)


async def _refuse_name_conflict(conn: asyncpg.Connection, ident: Identity) -> None:
    holder = await conn.fetchval(
        "SELECT name FROM users WHERE lower(name) = lower($1) AND issuer IS NULL "
        "AND is_active LIMIT 1", ident.name)
    if holder is not None:
        raise IssuerDenied(
            "name_conflict", 403,
            f"The name '{ident.name}' is already used by an ocellio account that did not "
            f"come from {ident.issuer}. The admin renames one of the two.",
            domain_code="name_conflict", setup_id=ident.setup_id)


async def _rename(conn: asyncpg.Connection, row: asyncpg.Record, ident: Identity) -> None:
    async with conn.transaction():
        await conn.execute("UPDATE users SET name = $2, updated_at = now() WHERE id = $1",
                           row["id"], ident.name)
        await record_auth_event(
            conn, event_type="user_renamed", user_id=str(row["id"]), actor=ident.issuer,
            source="mcp", detail={"old": row["name"], "new": ident.name, "via": "issuer"})


async def _create(conn: asyncpg.Connection, runtime: IssuerRuntime, ident: Identity) -> str:
    ceiling = runtime.config.ceiling
    async with conn.transaction():
        agent_id = await conn.fetchval(
            "INSERT INTO users (name, email, principal_type, owner_id, ceiling_permission, "
            "ceiling_contexts, ceiling_kinds, issuer, subject) "
            "VALUES ($1, $2, 'agent', $3, $4, $5, $6, $7, $8) "
            "ON CONFLICT (issuer, subject) WHERE issuer IS NOT NULL DO NOTHING RETURNING id",
            ident.name, f"agent+{uuid.uuid4().hex}@internal.ocellio",
            uuid.UUID(runtime.owner_id), ceiling.permission, ceiling.contexts,
            ceiling.kinds, ident.issuer, ident.subject)
        if agent_id is None:   # a parallel first contact won the race
            return str(await conn.fetchval(
                "SELECT id FROM users WHERE issuer = $1 AND subject = $2",
                ident.issuer, ident.subject))
        await record_auth_event(
            conn, event_type="agent_created", user_id=str(agent_id), actor=ident.issuer,
            source="mcp", detail={"name": ident.name, "owner_id": runtime.owner_id,
                                  "via": "issuer", "issuer": ident.issuer,
                                  "subject": ident.subject, "setup_id": ident.setup_id,
                                  "permission": ceiling.permission,
                                  "contexts": ceiling.contexts, "kinds": ceiling.kinds})
    return str(agent_id)


async def _log(conn: asyncpg.Connection, runtime: IssuerRuntime, ident: Identity | None, *,
               outcome: str, reason: str | None = None, via: str | None = None,
               user_id: str | None = None) -> None:
    """Best-effort like every auth event: a logging failure never changes the answer."""
    detail = {"issuer": runtime.config.issuer, "reason": reason, "via": via}
    if ident is not None:
        detail.update(subject=ident.subject, name=ident.name, setup_id=ident.setup_id)
    try:
        await record_auth_event(conn, event_type="issuer_credential", user_id=user_id,
                                actor=user_id or "public", source="mcp", outcome=outcome,
                                detail={k: v for k, v in detail.items() if v is not None})
    except Exception as exc:  # noqa: BLE001 — deliberate: logging must not break auth
        log.warning("issuer_credential event failed: %s", exc)
