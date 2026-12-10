"""v1-parity admin ops endpoints (rebrand of plexus src/routes/admin.ts):

  GET  /admin/backup       — full JSON export of the graph + registry + users;
                             ?include_audit=1 adds the event/auth audit logs
                             (opt-in: they carry PII — IPs, User-Agents, names).
  POST /admin/auth-reset   — recovery escape hatch: wipe auth state (users,
                             sessions, passkeys, challenges, tokens, OAuth
                             grants, share links), keep graph content.
                             Re-opens /bootstrap. Off unless
                             OCELLIO_ADMIN_AUTH_RESET_ENABLED=true (a57).
  POST /admin/db-reset     — dev reset: wipe all user state (graph, event log,
                             derived state, auth), keep the registry tables.
                             Off unless OCELLIO_ADMIN_DB_RESET_ENABLED=true (a52).

Auth is the ONE sanctioned exception to web-session auth: a static admin
Bearer token checked timing-safely against settings.admin_token_hash
(OCELLIO_ADMIN_TOKEN_HASH) — never the DB. This is the recovery path when
passkeys are gone and DB auth state may be unusable, and it ports v1's
cron+curl backup workflow unchanged:

    curl -H "Authorization: Bearer $TOKEN" https://host/admin/backup > b.json

After a reset, ensure_admin() re-seeds the bootstrap admin from the same
hash (users table is empty again), so POST /bootstrap/session works with the
very token that authorised the reset — the full lockout-recovery loop.
"""
from __future__ import annotations

import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.auth.tokens import hash_token
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.settings import settings
from ocellio.web.deps import get_pool

log = logging.getLogger("ocellio.admin_ops")

router = APIRouter(tags=["admin-ops"])

AUDIT_LIMIT = 1000  # v1: last 1000 activity_log entries, newest first

# jsonb columns come back from asyncpg as str (no codec on the pool) — parse
# them so the backup file holds structured objects, not embedded JSON strings.
_JSONB_COLS = {"properties", "payload", "detail", "inferred_schema"}

# v1 auth-reset wiped users/user_sessions/user_passkeys/personal_tokens. The
# ocellio equivalents add WebAuthn challenges and OAuth grants/codes/tokens
# (all user-bound auth state). share_tokens differ from v1 (preserved there):
# ocellio's FK is user_id … ON DELETE CASCADE, so they necessarily go with
# their owners — wiped explicitly so the count is reported honestly.
# Children first, users last, so every count is taken before any cascade.
AUTH_RESET_TABLES = (
    "user_sessions",
    "passkeys",
    "webauthn_challenges",
    "personal_tokens",
    "oauth_auth_codes",
    "oauth_access_tokens",
    "oauth_refresh_tokens",
    "share_tokens",
    "users",
)

# v1 db-reset wiped users/sessions/passkeys/personal_tokens/entities/edges/
# share_tokens/activity_log and preserved the registry (entity_kinds,
# relations). ocellio's user state spans the event log + projections + derived
# state; its registry family is schema_registry/canonical_keys/label_aliases/
# contexts (+ oauth_clients, which v1 also kept). FK-safe order: derived state
# and edges before nodes, share_tokens before nodes/users (node_id cascade).
DB_RESET_TABLES = (
    "embeddings",
    "curator_queue",
    "co_retrieval",
    "proposals",
    "share_tokens",
    "edges",
    "nodes",
    "events",
    "auth_events",
    "user_sessions",
    "passkeys",
    "webauthn_challenges",
    "personal_tokens",
    "oauth_auth_codes",
    "oauth_access_tokens",
    "oauth_refresh_tokens",
    "users",
)


# ---------------------------------------------------------------------------
# Auth: static admin Bearer token (v1 requireAdminToken)
# ---------------------------------------------------------------------------


def _deny_reason(request: Request) -> str | None:
    """None if the Bearer token hashes to the configured admin hash (timing-safe),
    else the refusal reason: 'unauthorized' (no token) or 'invalid_admin_token'."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header[len("Bearer "):].strip() if auth_header.startswith("Bearer ") else ""
    if not token:
        return "unauthorized"
    admin_hash = settings.admin_token_hash
    if not admin_hash or not hmac.compare_digest(hash_token(token), admin_hash):
        return "invalid_admin_token"
    return None


def _deny_response(reason: str) -> JSONResponse:
    if reason == "unauthorized":
        return JSONResponse(status_code=401, content={
            "error": "unauthorized", "message": "Missing or invalid Bearer token"})
    return JSONResponse(status_code=401, content={"error": "invalid_admin_token"})


def _check_admin_token(request: Request) -> JSONResponse | None:
    """Return a 401 response unless the Bearer token hashes to the configured
    admin hash (timing-safe). None means: authorised, proceed."""
    reason = _deny_reason(request)
    return None if reason is None else _deny_response(reason)


# a51 review: refusals are audited, so they must not become an unthrottled write
# path (pool starvation, a flood pushing real rows out of the backup's last-1000
# window). Per IP, only refusals count; a valid admin token is never throttled.
_ADMIN_DENY_LIMIT = InProcessRateLimiter(10, 600.0, count_blocked=False)
_ADMIN_DENY_REPORT = ReportThrottle(600.0)
_LIMITED = {"error": "rate_limited", "error_description": "Too many requests"}


async def _audit(pool: asyncpg.Pool, request: Request, endpoint: str, outcome: str,
                 *, authed: bool = True, **detail) -> None:
    """One admin_op auth event per /admin/* call, success or refusal (a51).
    Until a51 these endpoints left no trace at all: a silent GET /admin/backup
    could not be ruled out in the forensics of incident 06ace4e0. Best-effort."""
    await emit_auth_event(
        pool, event_type="admin_op", actor="admin_token" if authed else "public",
        ip=real_client_ip(request), user_agent=request.headers.get("user-agent"),
        source="admin", outcome=outcome, detail={"endpoint": endpoint, **detail})


async def _gate(request: Request, pool: asyncpg.Pool, endpoint: str) -> JSONResponse | None:
    """_check_admin_token plus the audit row for a refusal. Past 10 refusals per
    IP in 10 minutes the answer is 429 without a row; one rate_limit_hit per
    window and IP records the flood."""
    reason = _deny_reason(request)
    if reason is None:
        return None
    ip = real_client_ip(request)
    key = rate_key(ip)
    if _ADMIN_DENY_LIMIT.hit(key):
        if _ADMIN_DENY_REPORT.allow(key):
            await emit_auth_event(pool, event_type="rate_limit_hit", actor="public", ip=ip,
                                  user_agent=request.headers.get("user-agent"),
                                  source="admin", outcome="failure",
                                  detail={"endpoint": f"admin/{endpoint}"})
        return JSONResponse(status_code=429, content=_LIMITED,
                            headers={"Retry-After": str(int(_ADMIN_DENY_LIMIT.window))})
    await _audit(pool, request, endpoint, "failure", authed=False, reason=reason)
    return _deny_response(reason)


# ---------------------------------------------------------------------------
# Backup serialization
# ---------------------------------------------------------------------------


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str, dict)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)  # uuid.UUID, inet/ipaddress, …


def _row(record: asyncpg.Record) -> dict:
    out = {}
    for col, val in record.items():
        if col in _JSONB_COLS and isinstance(val, str):
            out[col] = json.loads(val)
        else:
            out[col] = _jsonable(val)
    return out


async def _fetch(conn: asyncpg.Connection, query: str) -> list[dict]:
    return [_row(r) for r in await conn.fetch(query)]


@router.get("/admin/backup")
async def backup(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    if (deny := await _gate(request, pool, "backup")) is not None:
        return deny
    include_audit = request.query_params.get("include_audit") == "1"
    # Logged before the export: a backup is the one call that leaves no other trace.
    await _audit(pool, request, "backup", "success", include_audit=include_audit)
    try:
        async with pool.acquire() as conn:
            data: dict = {
                "version": request.app.version,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                # v1 top-level keys, filled from ocellio's tables; search_tsv is
                # derived (regenerated on insert) and excluded. Secret-kind
                # nodes ARE included — admin-only, complete backup (v1 parity).
                "entities": await _fetch(conn, """
                    SELECT id, kind, title, body, properties, context, status,
                           merged_into, confidence, version, created_at, created_by,
                           updated_at, updated_by, last_event_seq
                      FROM nodes ORDER BY id"""),
                "edges": await _fetch(conn, """
                    SELECT id, src_id, dst_id, label, properties, context,
                           valid_from, valid_to, source, confidence, version,
                           created_at, created_by, last_event_seq
                      FROM edges ORDER BY id"""),
                "entity_kinds": await _fetch(conn, """
                    SELECT name, scope, observed_count, inferred_schema, status,
                           description, first_seen, last_seen
                      FROM schema_registry WHERE scope = 'kind' ORDER BY name"""),
                "relations": await _fetch(conn, """
                    SELECT name, scope, observed_count, inferred_schema, status,
                           description, first_seen, last_seen
                      FROM schema_registry WHERE scope = 'relation' ORDER BY name"""),
                # no hash/secret columns exist on users; explicit projection anyway
                "users": await _fetch(conn, """
                    SELECT id, name, email, is_admin, is_active, created_at, updated_at
                      FROM users ORDER BY created_at"""),
            }
            if include_audit:
                # v1's activity_log (PII: IP/User-Agent/usernames → opt-in) maps
                # onto ocellio's split audit: events (graph) + auth_events (auth).
                data["activity_log"] = await _fetch(conn, f"""
                    SELECT seq, id, event_type, target, target_id, payload, context,
                           actor, source, confidence, caused_by, idempotency_key,
                           created_at
                      FROM events ORDER BY seq DESC LIMIT {AUDIT_LIMIT}""")
                data["auth_events"] = await _fetch(conn, f"""
                    SELECT seq, id, event_type, user_id, actor, context, ip,
                           user_agent, source, outcome, detail, created_at
                      FROM auth_events ORDER BY seq DESC LIMIT {AUDIT_LIMIT}""")
    except Exception as exc:  # v1: 500 backup_failed with the error message
        log.exception("[admin/backup] failed")
        return JSONResponse(status_code=500,
                            content={"error": "backup_failed", "message": str(exc)})
    suffix = "-with-audit" if include_audit else ""
    filename = f"ocellio-backup{suffix}-{data['exported_at'][:10]}.json"
    return JSONResponse(content=data, headers={
        "Content-Disposition": f'attachment; filename="{filename}"'})


# ---------------------------------------------------------------------------
# Reset endpoints (shared mechanics)
# ---------------------------------------------------------------------------


async def _read_confirm(request: Request) -> tuple[str | None, JSONResponse | None]:
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
    except Exception:
        return None, JSONResponse(status_code=400, content={"error": "invalid_json"})
    return body.get("confirm"), None


async def _wipe_tables(conn: asyncpg.Connection, tables: tuple[str, ...]) -> dict[str, int]:
    """Count-then-DELETE each table; a per-table failure is logged, reported as
    -1, and does not stop the remaining tables (v1 graceful degradation)."""
    deleted: dict[str, int] = {}
    for table in tables:  # table names come from module constants, never input
        try:
            count = await conn.fetchval(f"SELECT count(*) FROM {table}")
            await conn.execute(f"DELETE FROM {table}")
            deleted[table] = count
        except Exception:
            log.exception("[admin] failed to wipe table %s", table)
            deleted[table] = -1
    return deleted


async def _reseed_admin(pool: asyncpg.Pool) -> bool:
    """Re-create the bootstrap admin from OCELLIO_ADMIN_TOKEN_HASH after a wipe
    (the ocellio equivalent of v1's env admin token surviving a reset) so
    POST /bootstrap/session works again without an app restart. Best-effort."""
    if not settings.admin_token_hash:
        return False
    try:
        await ensure_admin(pool, settings.admin_token_hash)
        return True
    except Exception:
        log.exception("[admin] admin re-seed after reset failed")
        return False


@router.post("/admin/auth-reset")
async def auth_reset(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    if (deny := await _gate(request, pool, "auth-reset")) is not None:
        return deny
    if not settings.admin_auth_reset_enabled:
        # a57: off in production like db-reset. Even the valid admin token is
        # refused and the attempt is recorded — the wipe takes every user,
        # token and share link with it.
        await _audit(pool, request, "auth-reset", "failure", result="disabled")
        return JSONResponse(status_code=403, content={
            "error": "auth_reset_disabled",
            "message": "auth-reset is disabled on this instance "
                       "(OCELLIO_ADMIN_AUTH_RESET_ENABLED is not set)."})
    result = "error"
    try:
        result, response = await _auth_reset(request, pool)
        return response
    finally:
        await _audit(pool, request, "auth-reset",
                     "failure" if result == "error" else "success", result=result)


async def _auth_reset(request: Request, pool: asyncpg.Pool) -> tuple[str, JSONResponse]:
    confirm, err = await _read_confirm(request)
    if err is not None:
        return "invalid_json", err
    if confirm != "RESET AUTH STATE":
        return "confirm_required", JSONResponse(status_code=400, content={
            "error": "confirm_required",
            "message": 'Pass {"confirm":"RESET AUTH STATE"} to wipe users, sessions, '
                       "passkeys, webauthn challenges, personal tokens, OAuth "
                       "grants and share tokens. Content (nodes, edges, events, "
                       "auth_events) stays intact."})
    async with pool.acquire() as conn:
        deleted = await _wipe_tables(conn, AUTH_RESET_TABLES)
    reseeded = await _reseed_admin(pool)
    log.info("[admin/auth-reset] wiped auth state: %s", deleted)
    return "wiped", JSONResponse(content={
        "ok": True, "deleted": deleted, "admin_reseeded": reseeded,
        "note": "Content (nodes, edges, events, auth_events) was intentionally "
                "preserved."})


@router.post("/admin/db-reset")
async def db_reset(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    if (deny := await _gate(request, pool, "db-reset")) is not None:
        return deny
    if not settings.admin_db_reset_enabled:
        # a52: off in production. Even the valid admin token is refused, and the
        # attempt is recorded — a wipe without a tested backup is unrecoverable.
        await _audit(pool, request, "db-reset", "failure", result="disabled")
        return JSONResponse(status_code=403, content={
            "error": "db_reset_disabled",
            "message": "db-reset is disabled on this instance "
                       "(OCELLIO_ADMIN_DB_RESET_ENABLED is not set)."})
    result = "error"
    try:
        result, response = await _db_reset(request, pool)
        return response
    finally:
        # After the wipe on purpose: db-reset empties auth_events, so this row is
        # the first of the new log instead of being wiped with the old one.
        await _audit(pool, request, "db-reset",
                     "failure" if result == "error" else "success", result=result)


async def _db_reset(request: Request, pool: asyncpg.Pool) -> tuple[str, JSONResponse]:
    confirm, err = await _read_confirm(request)
    if err is not None:
        return "invalid_json", err
    if confirm != "RESET ALL USER STATE":
        return "confirm_required", JSONResponse(status_code=400, content={
            "error": "confirm_required",
            "message": 'Pass {"confirm":"RESET ALL USER STATE"} to wipe users, '
                       "sessions, passkeys, personal tokens, OAuth grants, nodes, "
                       "edges, share tokens, derived state and the event/audit "
                       "logs."})
    async with pool.acquire() as conn:
        deleted = await _wipe_tables(conn, DB_RESET_TABLES)
    reseeded = await _reseed_admin(pool)
    log.info("[admin/db-reset] wiped user state: %s", deleted)
    return "wiped", JSONResponse(content={
        "ok": True, "deleted": deleted, "admin_reseeded": reseeded,
        "note": "Registry tables (schema_registry, canonical_keys, label_aliases, "
                "contexts) were intentionally left intact."})
