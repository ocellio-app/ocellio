"""
ocellio.auth.roles — change a human's role (ADR-AO 06aef45b E5, AO1).

Invariants (checked under a lock on the users table, in one transaction):
- Only humans have a role; an agent is never admin (E1, DB CHECK too).
- At least one active human admin always remains.
- The bootstrap admin (holder of the active ``bootstrap-admin`` sign-in token)
  keeps the admin role: the emergency login via env token hangs on it
  (plan 06afdc46, data-safety invariants).

Every change is written to auth_events with the old and the new value, in the
same transaction (G12: rights changes are kept without limit).
"""
from __future__ import annotations

import uuid

import asyncpg

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.bootstrap import ADMIN_LOGIN_LABEL


class RoleChangeRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def set_role(conn: asyncpg.Connection, *, user_id: str, make_admin: bool,
                   changed_by: str, ip: str | None = None,
                   user_agent: str | None = None) -> bool:
    """Set users.is_admin of a human. Returns True if the role changed,
    False if it already had that role. Raises RoleChangeRefused."""
    try:
        uid = uuid.UUID(str(user_id))
    except ValueError as exc:
        raise RoleChangeRefused("user_not_found", "User not found.") from exc
    async with conn.transaction():
        # Serialise role changes: two parallel demotions must not both see
        # "another admin is left".
        await conn.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
        row = await conn.fetchrow(
            "SELECT id, is_admin, is_active, principal_type, ceiling_permission, "
            "ceiling_contexts, ceiling_kinds FROM users WHERE id = $1", uid)
        if row is None:
            raise RoleChangeRefused("user_not_found", "User not found.")
        if row["principal_type"] != "human":
            raise RoleChangeRefused("agent_never_admin", "Agents never get a role.")
        if not row["is_active"]:
            raise RoleChangeRefused("user_inactive", "User is deactivated.")
        if bool(row["is_admin"]) == make_admin:
            return False
        if make_admin and (row["ceiling_permission"] or row["ceiling_contexts"]
                           or row["ceiling_kinds"]):
            # AO3: an admin with a ceiling would lose the web session (AO2).
            raise RoleChangeRefused(
                "ceiling_set", "Remove the ceiling before making this person admin.")
        if not make_admin:
            others = await conn.fetchval(
                "SELECT count(*) FROM users WHERE is_admin AND is_active "
                "AND principal_type = 'human' AND id <> $1", uid)
            if others == 0:
                raise RoleChangeRefused(
                    "last_admin", "At least one active admin must remain.")
            holds_bootstrap = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM personal_tokens WHERE user_id = $1 "
                "AND label = $2 AND revoked_at IS NULL)", uid, ADMIN_LOGIN_LABEL)
            if holds_bootstrap:
                raise RoleChangeRefused(
                    "bootstrap_admin",
                    "The bootstrap admin keeps the admin role (emergency login).")
        await conn.execute(
            "UPDATE users SET is_admin = $2, updated_at = now() WHERE id = $1",
            uid, make_admin)
        await record_auth_event(
            conn, event_type="role_changed", user_id=str(uid), actor=str(changed_by),
            ip=ip, user_agent=user_agent, source="web",
            detail={"old": "admin" if row["is_admin"] else "user",
                    "new": "admin" if make_admin else "user"})
    return True
