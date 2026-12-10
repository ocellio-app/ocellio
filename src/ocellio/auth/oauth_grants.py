"""
ocellio.auth.oauth_grants — the /einstellungen#clients listing and per-client
revoke (S4-B / W3), split out of auth.oauth.

AO4 (ADR-AO 06aef45b §3.6): a human also sees and revokes the grants they gave
on behalf of their agents (granted_by = the human). Each row is one
(client, acting principal) pair, so a client used both "as me" and "as agent X"
shows two rows that are revoked separately.
"""
from __future__ import annotations

from typing import Any

import asyncpg


async def list_granted_clients_for_user(
    conn: asyncpg.Connection, user_id: str
) -> list[dict[str, Any]]:
    """Active grants of *user_id*: their own and those for their agents.

    A grant is active while it has a live access token OR a live refresh
    token (AUTH-03: access tokens last 1 h, the refresh chain much longer —
    a grant must not vanish from the page while its chain still works).
    Grouped by client and acting principal; joins oauth_clients for name +
    redirect_uris and users for the principal's name. principal_id is the
    acting principal; as_agent is True for a grant made on behalf of an
    agent. active_tokens counts live access tokens; granted_at is the start
    of the oldest live chain (or the oldest live access token); skill_writes
    is True if a live token of the grant may change skills (AUTH-04).
    """
    rows = await conn.fetch(
        """
        WITH live AS (
            SELECT client_id, user_id, granted_by, created_at AS since,
                   last_used_at, 1 AS is_access, skill_writes
              FROM oauth_access_tokens
             WHERE revoked_at IS NULL AND expires_at > now()
            UNION ALL
            SELECT client_id, user_id, granted_by,
                   coalesce(chain_started_at, created_at), NULL, 0, skill_writes
              FROM oauth_refresh_tokens
             WHERE revoked_at IS NULL AND expires_at > now()
        )
        SELECT c.id::text            AS client_uuid,
               c.client_name         AS client_name,
               c.redirect_uris       AS redirect_uris,
               l.user_id::text       AS principal_id,
               u.name                AS principal_name,
               (l.user_id <> $1::uuid) AS as_agent,
               sum(l.is_access)      AS active_tokens,
               min(l.since)          AS granted_at,
               max(l.last_used_at)   AS last_used,
               bool_or(l.skill_writes) AS skill_writes
          FROM live l
          JOIN oauth_clients c ON c.id = l.client_id
          JOIN users u ON u.id = l.user_id
         WHERE (l.user_id = $1::uuid OR l.granted_by = $1::uuid)
         GROUP BY c.id, c.client_name, c.redirect_uris, l.user_id, u.name
         ORDER BY granted_at DESC
        """,
        str(user_id),
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["redirect_uris"] = list(r["redirect_uris"]) if r["redirect_uris"] is not None else []
        out.append(d)
    return out


async def revoke_client_for_user(
    conn: asyncpg.Connection, client_uuid: str, user_id: str,
    principal_id: str | None = None,
) -> int:
    """Revoke all access + refresh tokens of one client for one acting
    principal: *user_id* themselves (default) or one of the agents they
    granted for. Scoped in SQL to grants *user_id* owns (user_id = them or
    granted_by = them). Returns the number of access and refresh tokens
    revoked (AUTH-03: a grant whose access tokens expired still has a live
    refresh chain, which this ends). Idempotent."""
    principal = str(principal_id or user_id)
    args = (str(client_uuid), principal, str(user_id))
    where = """client_id = $1::uuid AND user_id = $2::uuid AND revoked_at IS NULL
               AND (user_id = $3::uuid OR granted_by = $3::uuid)"""
    refresh = await conn.execute(
        f"UPDATE oauth_refresh_tokens SET revoked_at = now() WHERE {where}", *args)
    result = await conn.execute(
        f"UPDATE oauth_access_tokens SET revoked_at = now() WHERE {where}", *args)
    # asyncpg returns e.g. "UPDATE 3" — parse the affected-row counts.
    try:
        return int(result.split()[-1]) + int(refresh.split()[-1])
    except (ValueError, IndexError):
        return 0
