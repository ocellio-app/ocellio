"""Data of Settings → About (task 06b1aa53; owner 2026-12-10: "eine "About"
section wo die aktuelle version + health + status + overviews über das System
und den zustand einsehbar ist").

``public_info`` is shown to everyone: version, commit, licence and source
(AGPL-3.0 §13 asks to offer the source to every user over the network).
``admin_info`` adds health, graph, access and runtime. Neither ever contains a
secret value: settings only appear as "configured / not configured".
"""
from __future__ import annotations

import platform
import time
from datetime import datetime, timezone
from typing import Any

import asyncpg
import httpx

from ocellio.auth.issuer_config import IssuerConfigError, load_issuer_config
from ocellio.integrations import github_app
from ocellio.settings import settings
from ocellio.version import release_info

SOURCE_URL = "https://github.com/ocellio-app/ocellio"
LICENSE = "AGPL-3.0"
# The sidecar dumps hourly by default; no run for a day means it stopped.
BACKUP_STALE_HOURS = 24
# Import time of this module, close enough to the process start for "up since".
STARTED_AT = datetime.now(timezone.utc)


def public_info() -> dict[str, Any]:
    info = release_info()
    commit = info.get("commit") or "unknown"
    return {
        **info,
        "commit_short": commit[:7] if commit != "unknown" else commit,
        "commit_url": f"{SOURCE_URL}/commit/{commit}" if commit != "unknown" else None,
        "source_url": SOURCE_URL,
        "license": LICENSE,
    }


async def _scalar(conn: asyncpg.Connection, sql: str, *args: Any) -> Any:
    """One value, or None when the table is not there (fresh or partial DB)."""
    try:
        return await conn.fetchval(sql, *args)
    except asyncpg.UndefinedTableError:
        return None


async def _sidecar_ok() -> bool | None:
    """None = embeddings run in-process (stub), else whether /health answers."""
    if settings.stub_sidecar:
        return None
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(settings.sidecar_url.rstrip("/") + "/health")
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def issuer_state() -> str:
    """on / off / error, from the deployment settings (OCELLIO_IDENTITY_*)."""
    try:
        return "on" if load_issuer_config(settings) else "off"
    except IssuerConfigError:
        return "error"


async def _health(conn: asyncpg.Connection) -> dict[str, Any]:
    t0 = time.perf_counter()
    await conn.execute("SELECT 1")
    db_ms = round((time.perf_counter() - t0) * 1000, 1)
    mig = await conn.fetchrow(
        "SELECT count(*) AS n, max(name) AS latest, max(applied_at) AS at FROM _migrations")
    try:
        # The newest finished run: hourly ('scheduled') or before a migration.
        backup = await conn.fetchrow(
            "SELECT finished_at, ok, reason = 'scheduled' AS scheduled, "
            "finished_at < now() - make_interval(hours => $1) AS stale "
            "FROM _backup_requests WHERE finished_at IS NOT NULL "
            "ORDER BY finished_at DESC LIMIT 1", BACKUP_STALE_HOURS)
    except asyncpg.UndefinedTableError:
        backup = None
    app = await github_app.get_app(conn)
    repos = await _scalar(conn, "SELECT count(*) FROM github_repos WHERE removed_at IS NULL")
    return {
        "db_ms": db_ms,
        "migrations": mig["n"] if mig else 0,
        "migration_latest": (mig["latest"] or "").removesuffix(".sql") if mig else "",
        "migration_at": mig["at"] if mig else None,
        "backup_at": backup["finished_at"] if backup else None,
        "backup_ok": bool(backup["ok"]) if backup else None,
        "backup_scheduled": bool(backup["scheduled"]) if backup else False,
        "backup_stale": bool(backup["stale"]) if backup else False,
        "sidecar_ok": await _sidecar_ok(),
        "curator_pending": await _scalar(
            conn, "SELECT count(*) FROM curator_queue WHERE processed_at IS NULL") or 0,
        "proposals_pending": await _scalar(
            conn, "SELECT count(*) FROM proposals WHERE status = 'pending'") or 0,
        "mail": bool(settings.postal_url and settings.postal_api_key and settings.mail_from),
        "github": bool(app),
        "github_repos": repos or 0,
        "issuer": issuer_state(),
    }


async def _graph(conn: asyncpg.Connection) -> dict[str, Any]:
    row = await conn.fetchrow(
        "SELECT count(*) FILTER (WHERE status = 'active') AS entries, "
        "count(DISTINCT kind) FILTER (WHERE status = 'active') AS kinds, "
        "count(*) FILTER (WHERE status = 'active' AND kind = 'project') AS projects, "
        "count(DISTINCT context) FILTER (WHERE status = 'active') AS contexts FROM nodes")
    edges = await conn.fetchrow(
        "SELECT count(*) AS n, count(DISTINCT label) AS labels FROM edges WHERE valid_to IS NULL")
    events = await conn.fetchrow("SELECT count(*) AS n, max(created_at) AS last FROM events")
    emb = await conn.fetchrow(
        "SELECT count(*) AS n, mode() WITHIN GROUP (ORDER BY e.model) AS model "
        "FROM embeddings e JOIN nodes n ON n.id = e.node_id WHERE n.status = 'active'")
    return {**dict(row), "edges": edges["n"], "relations": edges["labels"],
            "events": events["n"], "last_event": events["last"],
            "embedded": emb["n"], "embedding_model": emb["model"]}


async def _access(conn: asyncpg.Connection) -> dict[str, Any]:
    users = await conn.fetchrow(
        "SELECT count(*) FILTER (WHERE principal_type = 'human') AS people, "
        "count(*) FILTER (WHERE principal_type = 'human' AND is_admin) AS admins, "
        "count(*) FILTER (WHERE principal_type = 'agent') AS agents, "
        # Passkey first or passkey only in force (auth/signin_method.effective_method):
        # a passkey exists and the account did not choose "passkey or token".
        "count(*) FILTER (WHERE principal_type = 'human' "
        "  AND signin_method IS DISTINCT FROM 'passkey_or_token' "
        "  AND EXISTS (SELECT 1 FROM passkeys p WHERE p.user_id = users.id)) AS passkey_first "
        "FROM users WHERE is_active")
    apps = await _scalar(
        conn, "SELECT count(DISTINCT client_id) FROM oauth_access_tokens "
              "WHERE revoked_at IS NULL AND expires_at > now()")
    sessions = await _scalar(
        conn, "SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL AND expires_at > now()")
    return {**dict(users), "apps": apps or 0, "sessions": sessions or 0}


async def _runtime(conn: asyncpg.Connection, base_url: str) -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "postgres": await conn.fetchval("SHOW server_version"),
        "pgvector": await _scalar(
            conn, "SELECT extversion FROM pg_extension WHERE extname = 'vector'"),
        "public_origin": settings.rp_origin,
        "mcp_endpoint": base_url.rstrip("/") + "/mcp",
        "started_at": STARTED_AT,
    }


async def admin_info(pool: asyncpg.Pool, *, base_url: str) -> dict[str, Any]:
    async with pool.acquire() as conn:
        return {
            "health": await _health(conn),
            "graph": await _graph(conn),
            "access": await _access(conn),
            "runtime": await _runtime(conn, base_url),
        }
