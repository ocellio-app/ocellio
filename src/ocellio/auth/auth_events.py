"""Auth/security event log (auth_events table) — C4/C5.

The event-sourced `events` table only holds node/edge mutations (target/target_id
NOT NULL uuid). Auth events (login, logout, session, passkey, oauth, token,
rate-limit, mcp_request) have no node/edge target, so they live in `auth_events`.

Emission is **best-effort**: a logging failure must never break the auth flow
(mirrors v1's audit() helper). Use `emit(pool, ...)` from call sites that don't
already hold a connection; `record_auth_event(conn, ...)` to log within an
existing transaction.
"""
from __future__ import annotations

import ipaddress
import json
import logging

import asyncpg

log = logging.getLogger("ocellio.auth_events")

# Taxonomy (mirrors v1 activity_log auth/security events; drops the graph-mutation
# noise that ocellio already captures in `events`).
EVENT_TYPES = {
    "login_success", "login_failure", "logout", "passkey_enrolled",
    "session_created", "session_revoked",
    "oauth_client_register", "oauth_authorize_allow", "oauth_authorize_deny",
    "oauth_token_issue", "oauth_token_refresh", "oauth_token_invalid",
    "oauth_token_revoke", "oauth_refresh_reuse", "token_issued", "token_revoked",
    "rate_limit_hit", "mcp_request",
    # F040 backfill (ops.canonicalize_scopes): one row per credential whose
    # stored scope was rewritten to canonical values — the audit trail for a
    # security-relevant change that no user triggered.
    "token_scope_canonicalized",
    # a50 (auth.bootstrap.sync_admin_login_token): the admin's sign-in token was
    # re-keyed to a rotated env admin token at startup.
    "token_rotated",
    # a51 (incident 06ace4e0 forensics): every /admin/* call, and passkey
    # removals, which used to leave no trace at all.
    "admin_op", "passkey_deleted",
    # AO1 (ADR-AO E5): a human's role changed; detail holds old and new.
    "role_changed",
    # AO2: a known credential was refused by effective_scope (owner_inactive,
    # principal_inactive, scope_empty) on the REST path; MCP logs mcp_request.
    "token_denied",
    # AO3: agents (self-service), rename (G6), ceiling, owner change (G9),
    # deactivation — the trail of who may act for whom.
    "agent_created", "user_renamed", "ceiling_changed", "owner_changed",
    "user_deactivated",
    # koseki S1-07: a credential of an identity issuer was checked (accepted
    # or refused); detail holds issuer, subject, name, setup_id, never the token.
    "issuer_credential",
    # Task 06b18320: an account's sign-in method changed (by the person, or an
    # admin switching "Passkey only" off); detail holds old and new.
    "signin_method_changed",
}

# G12 (plan 06afdc46): auth_events are kept one year; changes of rights,
# owner and name are kept without limit.
RETENTION_DAYS = 365
KEEP_FOREVER = frozenset({
    "role_changed", "ceiling_changed", "owner_changed", "user_renamed",
    "agent_created", "user_deactivated", "token_scope_canonicalized",
    "signin_method_changed",
})


async def record_auth_event(
    conn: asyncpg.Connection,
    *,
    event_type: str,
    user_id: str | None = None,
    actor: str | None = None,
    context: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    source: str = "web",
    outcome: str = "success",
    detail: dict | None = None,
) -> None:
    """Insert one auth_events row on a caller-provided connection."""
    await conn.execute(
        "INSERT INTO auth_events "
        "(event_type, user_id, actor, context, ip, user_agent, source, outcome, detail) "
        "VALUES ($1, $2::uuid, $3, $4, $5::inet, $6, $7, $8, $9::jsonb)",
        event_type, user_id, actor, context, _inet_or_none(ip), user_agent, source,
        outcome, json.dumps(detail or {}))


def _inet_or_none(ip: str | None) -> str | None:
    """ip is an inet column: a non-address — real_client_ip()'s "anon"
    fallback — failed the INSERT, and emit() then dropped the whole event
    (a48). Such a value is stored as NULL instead."""
    if not ip:
        return None
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None
    return ip


async def emit(pool: asyncpg.Pool, **kw) -> None:
    """Best-effort emit on a fresh connection. Never raises — auth logging must
    not break the auth flow; failures are logged at WARNING."""
    try:
        async with pool.acquire() as conn:
            await record_auth_event(conn, **kw)
    except Exception as exc:  # noqa: BLE001 — deliberate: logging must not break auth
        log.warning("auth_event emit failed (%s): %s", kw.get("event_type"), exc)


async def prune(conn: asyncpg.Connection, *, keep_days: int = RETENTION_DAYS) -> int:
    """Delete auth_events older than *keep_days*, except KEEP_FOREVER (G12).
    Returns the number of rows deleted."""
    result = await conn.execute(
        "DELETE FROM auth_events WHERE created_at < now() - make_interval(days => $1) "
        "AND event_type <> ALL($2::text[])", keep_days, sorted(KEEP_FOREVER))
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0
