"""
ocellio.auth.principals_admin — rename (G6), ceiling of a human (ADR-AO §3.5)
and agent owner change (E4, G9). Plan 06afdc46.

Every change runs under the same users-table lock as auth.roles.set_role (so a
role change and a ceiling change never race) and writes auth_events with the
old and the new value in the same transaction. These event types are kept
without limit (G12, auth_events.KEEP_FOREVER).

Renaming changes only the display: events keep the UUID, history stays intact.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import asyncpg

from ocellio.auth.agents import NAME_RE
from ocellio.auth.auth_events import record_auth_event

_PERMS = ("read", "write", "admin")


class PrincipalChangeRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _uuid(value: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError as exc:
        raise PrincipalChangeRefused("user_not_found", "User not found.") from exc


async def _locked_row(conn: asyncpg.Connection, user_id: object) -> asyncpg.Record:
    await conn.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
    row = await conn.fetchrow(
        "SELECT id, name, email, is_admin, is_active, principal_type, owner_id, "
        "ceiling_permission, ceiling_contexts, ceiling_kinds FROM users WHERE id = $1",
        _uuid(user_id))
    if row is None:
        raise PrincipalChangeRefused("user_not_found", "User not found.")
    return row


async def rename_user(conn: asyncpg.Connection, *, user_id: str, name: str,
                      email: str | None, changed_by: str, ip: str | None = None,
                      user_agent: str | None = None) -> bool:
    """Set name (and, for a human, email). email None keeps the current one.
    Returns False when nothing changed."""
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise PrincipalChangeRefused(
            "invalid_name", "Name: 1–64 letters, digits, space, dot, dash or underscore.")
    if email is not None:
        email = email.strip()
        if not email or "@" not in email or len(email) > 254 or " " in email:
            raise PrincipalChangeRefused("invalid_email", "Invalid email address.")
    async with conn.transaction():
        row = await _locked_row(conn, user_id)
        if row["principal_type"] == "agent":
            email = None  # an agent's address is internal, never shown or edited
        new_email = row["email"] if email is None else email
        if name == row["name"] and new_email == row["email"]:
            return False
        if new_email != row["email"] and await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM users WHERE lower(email) = lower($1) "
                "AND id <> $2)", new_email, row["id"]):
            raise PrincipalChangeRefused("email_taken", "That email is already in use.")
        await conn.execute("UPDATE users SET name = $2, email = $3, updated_at = now() "
                           "WHERE id = $1", row["id"], name, new_email)
        await record_auth_event(
            conn, event_type="user_renamed", user_id=str(row["id"]), actor=str(changed_by),
            ip=ip, user_agent=user_agent, source="web",
            detail={"old": {"name": row["name"], "email": row["email"]},
                    "new": {"name": name, "email": new_email}})
    return True


def _ceiling(row: Any) -> dict:
    return {"permission": row["ceiling_permission"],
            "contexts": list(row["ceiling_contexts"]) if row["ceiling_contexts"] else None,
            "kinds": list(row["ceiling_kinds"]) if row["ceiling_kinds"] else None}


async def set_ceiling(conn: asyncpg.Connection, *, user_id: str, permission: str | None,
                      contexts: list[str] | None, kinds: list[str] | None,
                      changed_by: str, ip: str | None = None,
                      user_agent: str | None = None) -> bool:
    """Set (or clear, all None) the ceiling of a human. Refused for admins:
    an admin with a ceiling would lose the web session (AO2) and could lock
    the instance out of administration — demote first."""
    if permission is not None and permission not in _PERMS:
        raise PrincipalChangeRefused("invalid_permission", "Invalid permission.")
    for vals in (contexts, kinds):
        if vals and any(not v.strip() for v in vals):
            raise PrincipalChangeRefused("invalid_scope", "Invalid scope: empty value.")
    new = {"permission": permission,
           "contexts": sorted(set(contexts)) if contexts else None,
           "kinds": sorted(set(kinds)) if kinds else None}
    async with conn.transaction():
        row = await _locked_row(conn, user_id)
        if row["principal_type"] != "human":
            raise PrincipalChangeRefused(
                "not_human", "An agent's rights are set by its owner.")
        if not row["is_active"]:
            raise PrincipalChangeRefused("user_inactive", "User is deactivated.")
        if row["is_admin"] and any(new.values()):
            raise PrincipalChangeRefused(
                "admin_no_ceiling", "Admins carry no ceiling. Make them a user first.")
        old = _ceiling(row)
        if old == new:
            return False
        await conn.execute(
            "UPDATE users SET ceiling_permission = $2, ceiling_contexts = $3, "
            "ceiling_kinds = $4, updated_at = now() WHERE id = $1",
            row["id"], new["permission"], new["contexts"], new["kinds"])
        await record_auth_event(
            conn, event_type="ceiling_changed", user_id=str(row["id"]),
            actor=str(changed_by), ip=ip, user_agent=user_agent, source="web",
            detail={"old": old, "new": new})
    return True


async def set_owner(conn: asyncpg.Connection, *, agent_id: str, new_owner_id: str,
                    changed_by: str, ip: str | None = None,
                    user_agent: str | None = None) -> bool:
    """Hang an agent under another active human (E4). False if unchanged."""
    async with conn.transaction():
        agent = await _locked_row(conn, agent_id)
        if agent["principal_type"] != "agent":
            raise PrincipalChangeRefused("not_agent", "Only agents have an owner.")
        owner = await conn.fetchrow(
            "SELECT id, principal_type, is_active FROM users WHERE id = $1",
            _uuid(new_owner_id))
        if owner is None or owner["principal_type"] != "human" or not owner["is_active"]:
            raise PrincipalChangeRefused(
                "owner_invalid", "The new owner must be an active person.")
        if owner["id"] == agent["owner_id"]:
            return False
        await conn.execute("UPDATE users SET owner_id = $2, updated_at = now() "
                           "WHERE id = $1", agent["id"], owner["id"])
        await record_auth_event(
            conn, event_type="owner_changed", user_id=str(agent["id"]),
            actor=str(changed_by), ip=ip, user_agent=user_agent, source="web",
            detail={"old": str(agent["owner_id"]), "new": str(owner["id"])})
    return True


async def owner_history(conn: asyncpg.Connection, agent_id: str) -> list[dict[str, Any]]:
    """G9: creation and every owner change of an agent, newest first, with
    display names resolved (by UUID — a later rename shows the current name)."""
    rows = await conn.fetch(
        "SELECT e.event_type, e.created_at, e.actor, e.detail "
        "  FROM auth_events e WHERE e.user_id = $1 "
        "   AND e.event_type IN ('agent_created', 'owner_changed') "
        " ORDER BY e.seq DESC", _uuid(agent_id))
    ids: set[str] = set()
    parsed = []
    for r in rows:
        det = r["detail"]
        if isinstance(det, str):
            det = json.loads(det)
        det = det or {}
        old = det.get("old")
        new = det.get("new") if r["event_type"] == "owner_changed" else det.get("owner_id")
        ids.update(v for v in (old, new, r["actor"]) if v)
        parsed.append((r, old, new))
    names: dict[str, str] = {}
    valid = []
    for v in ids:
        try:
            valid.append(uuid.UUID(v))
        except ValueError:
            continue
    if valid:
        names = {str(x["id"]): x["name"] for x in await conn.fetch(
            "SELECT id, name FROM users WHERE id = ANY($1::uuid[])", valid)}
    return [{"at": r["created_at"], "what": r["event_type"],
             "old": names.get(old, old) if old else None,
             "new": names.get(new, new) if new else None,
             "by": names.get(r["actor"], r["actor"]) if r["actor"] else None}
            for r, old, new in parsed]
