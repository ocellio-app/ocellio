"""DB access layer for webhook_sources (mirrors auth/users.py for personal_tokens).

generic sources store sha256(whk_ token) (secret_hash) and are the ONLY type
that can still be created here. github rows (Fernet-encrypted HMAC secret in
secret_enc) are legacy leftovers: type='github' is refused for new sources, the
old /hooks/github/{slug} route is gone, and no page renders such rows any more —
they survive purely as revoked history, never read to authenticate a delivery.
New GitHub connections go through the GitHub App (ocellio.integrations.github_app,
which also owns project connection status and the github_repo write). Lookups only
ever return enabled, non-revoked rows. Pure asyncpg + tokens helpers — no FastAPI."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import asyncpg

from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import canonicalize_scope, canonicalize_value
from ocellio.auth.tokens import generate_webhook_token, hash_token
from ocellio.settings import settings

_COLS = ("id, name, slug, type, secret_enc, scope_permission, scope_contexts, "
         "scope_kinds, target_context, enabled, last_used_at, revoked_at, "
         "created_at, project_id")


class WebhookLimitError(Exception):
    """Raised when the active-source cap is reached."""


@dataclass(frozen=True)
class WebhookSource:
    id: str
    name: str
    slug: str
    type: str
    scope: Scope
    target_context: str
    enabled: bool
    secret_enc: bytes | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime
    project_id: str | None = None


def _row(r: asyncpg.Record) -> WebhookSource:
    return WebhookSource(
        id=str(r["id"]), name=r["name"], slug=r["slug"], type=r["type"],
        scope=Scope(permission=r["scope_permission"],
                    contexts=list(r["scope_contexts"]) if r["scope_contexts"] is not None else None,
                    kinds=list(r["scope_kinds"]) if r["scope_kinds"] is not None else None),
        target_context=r["target_context"], enabled=r["enabled"],
        secret_enc=bytes(r["secret_enc"]) if r["secret_enc"] is not None else None,
        last_used_at=r["last_used_at"], revoked_at=r["revoked_at"],
        created_at=r["created_at"],
        project_id=str(r["project_id"]) if r["project_id"] is not None else None)


async def count_active(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM webhook_sources WHERE revoked_at IS NULL AND enabled")


async def create_source(conn: asyncpg.Connection, *, name: str, slug: str,
                        type: str, scope: Scope, target_context: str,
                        created_by: str | None,
                        project_id: str | None = None) -> tuple[WebhookSource, str]:
    """Create a generic source; returns (row, plaintext whk_ token — shown once).
    type='github' is refused: since the GitHub App (Spec 2026-09-09) existing
    legacy rows survive only as revoked history and no page renders them.

    Scope and target_context are stored canonical (ADR 2026-07-02, F040), like
    personal tokens: the hook persists nodes under the resolved context, so a
    surface-form scope would never match. Raises InvalidScopeValue for a blank
    scope entry or target_context."""
    if type == "github":
        raise ValueError("github sources are created via the GitHub App")
    if type != "generic":
        raise ValueError(f"unknown webhook source type {type!r}")
    scope, _ = await canonicalize_scope(conn, scope)
    target_context, _ = await canonicalize_value(conn, "context", target_context)
    # Prepare token material before entering the transaction so we don't hold
    # the advisory lock longer than necessary.
    plaintext = generate_webhook_token()
    secret_hash = hash_token(plaintext)

    async with conn.transaction():
        # Serialise concurrent cap checks: only one caller at a time can hold
        # this transaction-scoped advisory lock, so the count + insert are
        # effectively atomic across sessions.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('webhook_sources_cap'))")

        if await count_active(conn) >= settings.max_webhook_sources:
            raise WebhookLimitError(
                f"webhook source limit reached ({settings.max_webhook_sources})")

        row = await conn.fetchrow(
            f"""INSERT INTO webhook_sources
                  (name, slug, type, secret_enc, secret_hash, scope_permission,
                   scope_contexts, scope_kinds, target_context, created_by, project_id)
                VALUES ($1,$2,$3,NULL,$4,$5,$6,$7,$8,$9,$10)
                RETURNING {_COLS}""",
            name, slug, type, secret_hash, scope.permission,
            scope.contexts, scope.kinds, target_context,
            created_by, project_id)
    return _row(row), plaintext


async def list_sources(conn: asyncpg.Connection) -> list[WebhookSource]:
    rows = await conn.fetch(
        f"SELECT {_COLS} FROM webhook_sources ORDER BY revoked_at NULLS FIRST, created_at DESC")
    return [_row(r) for r in rows]


async def get_source_by_token_hash(conn: asyncpg.Connection, token_hash: str) -> WebhookSource | None:
    r = await conn.fetchrow(
        f"SELECT {_COLS} FROM webhook_sources "
        f"WHERE secret_hash=$1 AND type='generic' AND revoked_at IS NULL AND enabled",
        token_hash)
    return _row(r) if r else None


async def set_enabled(conn: asyncpg.Connection, source_id: str, enabled: bool) -> bool:
    res = await conn.execute(
        "UPDATE webhook_sources SET enabled=$2 WHERE id=$1::uuid AND revoked_at IS NULL",
        source_id, enabled)
    return res.endswith(" 1")


async def revoke_source(conn: asyncpg.Connection, source_id: str) -> bool:
    res = await conn.execute(
        "UPDATE webhook_sources SET revoked_at=now(), enabled=false "
        "WHERE id=$1::uuid AND revoked_at IS NULL", source_id)
    return res.endswith(" 1")


async def touch_last_used(conn: asyncpg.Connection, source_id: str) -> None:
    await conn.execute(
        "UPDATE webhook_sources SET last_used_at=now() WHERE id=$1::uuid", source_id)
