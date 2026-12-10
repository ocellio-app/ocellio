"""
ocellio.auth.agents — self-service agent principals (AO3; ADR-AO 06aef45b E2,
E7; plan 06afdc46 G3, G7).

Every human creates and runs their own agents. The agent's rights live on the
principal (its ceiling); its one active token carries the same scope, so a
rotation never widens or narrows anything (G7: one active token per agent,
rotating replaces the old one; parallel runners are separate agents).

The chosen rights must lie within the owner's own ceiling; effective_scope
clamps dynamically on top of that (owner ceiling change, owner off ⇒ agent off).
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, revoke_all_personal_tokens

AGENT_TOKEN_LABEL = "agent"
NAME_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")
DEFAULT_LIFETIME_DAYS = 90  # G3: pre-filled, freely changeable up to unlimited
MAX_LIFETIME_DAYS = 3650
EXPIRY_WARN_DAYS = 14


class AgentRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def parse_lifetime(raw: str) -> datetime | None:
    """Form value → expires_at. Blank = unlimited (E7). Raises AgentRefused."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError as exc:
        raise AgentRefused("invalid_lifetime", "Invalid token lifetime.") from exc
    if not 1 <= days <= MAX_LIFETIME_DAYS:
        raise AgentRefused("invalid_lifetime",
                           f"Token lifetime must be 1–{MAX_LIFETIME_DAYS} days or blank.")
    return datetime.now(timezone.utc) + timedelta(days=days)


def _uuid(value: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError as exc:
        raise AgentRefused("not_found", "Agent not found.") from exc


def owner_choices(owner: dict[str, Any], contexts: list[str], kinds: list[str]) -> dict:
    """What an owner may hand out: permissions ≤ own ceiling, contexts/kinds ⊆
    own ceiling (or everything known when the owner has none)."""
    perms = ["read"] if owner.get("ceiling_permission") == "read" else ["read", "write"]
    return {"agent_permissions": perms,
            "agent_contexts": list(owner.get("ceiling_contexts") or contexts),
            "agent_kinds": list(owner.get("ceiling_kinds") or kinds)}


def _check_within(owner: asyncpg.Record, permission: str,
                  contexts: list[str] | None, kinds: list[str] | None) -> None:
    if permission not in ("read", "write"):
        raise AgentRefused("invalid_permission", "An agent gets read or write.")
    if owner["ceiling_permission"] == "read" and permission == "write":
        raise AgentRefused("above_ceiling", "Write is above your own ceiling.")
    for chosen, limit, what in ((contexts, owner["ceiling_contexts"], "contexts"),
                                (kinds, owner["ceiling_kinds"], "kinds")):
        if limit and (not chosen or not set(chosen) <= set(limit)):
            raise AgentRefused("above_ceiling",
                               f"Choose {what} within your own ceiling.")
    for chosen in (contexts, kinds):
        if chosen and any(not v.strip() for v in chosen):
            raise AgentRefused("invalid_scope", "Invalid scope: empty value.")


async def create_agent(conn: asyncpg.Connection, *, owner_id: str, name: str,
                       permission: str, contexts: list[str] | None,
                       kinds: list[str] | None, expires_at: datetime | None,
                       ip: str | None = None,
                       user_agent: str | None = None) -> tuple[str, str]:
    """Create an agent owned by *owner_id* plus its one token.
    Returns (agent_id, plaintext token). Raises AgentRefused."""
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise AgentRefused("invalid_name",
                           "Name: 1–64 letters, digits, space, dot, dash or underscore.")
    contexts = sorted(set(contexts)) if contexts else None
    kinds = sorted(set(kinds)) if kinds else None
    async with conn.transaction():
        owner = await conn.fetchrow(
            "SELECT id, principal_type, is_active, ceiling_permission, ceiling_contexts, "
            "ceiling_kinds FROM users WHERE id = $1 FOR SHARE", _uuid(owner_id))
        if owner is None or not owner["is_active"] or owner["principal_type"] != "human":
            raise AgentRefused("owner_invalid", "Only an active person can own agents.")
        _check_within(owner, permission, contexts, kinds)
        agent_id = await conn.fetchval(
            "INSERT INTO users (name, email, principal_type, owner_id, ceiling_permission, "
            "ceiling_contexts, ceiling_kinds) VALUES ($1, $2, 'agent', $3, $4, $5, $6) "
            "RETURNING id",
            name, f"agent+{uuid.uuid4().hex}@internal.ocellio", owner["id"],
            permission, contexts, kinds)
        plaintext = generate_personal_token()
        tok = await create_personal_token(
            conn, user_id=str(agent_id), token_hash=hash_token(plaintext),
            scope=Scope(permission=permission, contexts=contexts, kinds=kinds),  # type: ignore[arg-type]
            label=AGENT_TOKEN_LABEL, expires_at=expires_at)
        await record_auth_event(
            conn, event_type="agent_created", user_id=str(agent_id), actor=str(owner_id),
            ip=ip, user_agent=user_agent, source="web",
            detail={"name": name, "owner_id": str(owner["id"]), "permission": permission,
                    "contexts": contexts, "kinds": kinds, "token_id": str(tok["id"]),
                    "expires_at": expires_at.isoformat() if expires_at else None})
    return str(agent_id), plaintext


_RANK = {"read": 0, "write": 1}


def _narrow(current: list[str] | None, chosen: list[str] | None, what: str) -> list[str] | None:
    """A narrower limit: nothing chosen keeps the current one; a choice must
    lie within the current limit (None = no limit, anything goes)."""
    if chosen and any(not v.strip() for v in chosen):
        raise AgentRefused("invalid_scope", "Invalid scope: empty value.")
    picked = sorted({v.strip() for v in chosen or []})
    if not picked:
        return sorted(current) if current else None
    if current and not set(picked) <= set(current):
        raise AgentRefused("wider", f"Choose {what} within the agent's current rights.")
    return picked


async def narrow_agent_ceiling(conn: asyncpg.Connection, *, owner_id: str, agent_id: str,
                               permission: str, contexts: list[str] | None,
                               kinds: list[str] | None, ip: str | None = None,
                               user_agent: str | None = None) -> bool:
    """Make an agent's ceiling narrower, never wider (koseki S1-07: also for
    agents from an identity issuer). effective_scope applies it on the next
    request. False if nothing changed. Raises AgentRefused."""
    async with conn.transaction():
        agent = await _own_agent(conn, owner_id, agent_id)
        if not agent["is_active"]:
            raise AgentRefused("inactive", "Agent is deactivated.")
        old_perm = agent["ceiling_permission"] or "write"
        if permission not in _RANK:
            raise AgentRefused("invalid_permission", "An agent gets read or write.")
        if _RANK[permission] > _RANK.get(old_perm, 1):
            raise AgentRefused("wider", "Rights can only be narrowed here.")
        old = {"permission": old_perm,
               "contexts": sorted(agent["ceiling_contexts"]) if agent["ceiling_contexts"] else None,
               "kinds": sorted(agent["ceiling_kinds"]) if agent["ceiling_kinds"] else None}
        new = {"permission": permission,
               "contexts": _narrow(agent["ceiling_contexts"], contexts, "contexts"),
               "kinds": _narrow(agent["ceiling_kinds"], kinds, "kinds")}
        if old == new:
            return False
        await conn.execute(
            "UPDATE users SET ceiling_permission = $2, ceiling_contexts = $3, "
            "ceiling_kinds = $4, updated_at = now() WHERE id = $1",
            agent["id"], new["permission"], new["contexts"], new["kinds"])
        await record_auth_event(
            conn, event_type="ceiling_changed", user_id=str(agent["id"]),
            actor=str(owner_id), ip=ip, user_agent=user_agent, source="web",
            detail={"old": old, "new": new, "via": "owner"})
    return True


async def _own_agent(conn: asyncpg.Connection, owner_id: str, agent_id: str) -> asyncpg.Record:
    row = await conn.fetchrow(
        "SELECT id, name, is_active, ceiling_permission, ceiling_contexts, ceiling_kinds, "
        "issuer FROM users WHERE id = $1 AND principal_type = 'agent' AND owner_id = $2 "
        "FOR UPDATE", _uuid(agent_id), _uuid(owner_id))
    if row is None:
        raise AgentRefused("not_found", "Agent not found.")
    return row


async def rotate_agent_token(conn: asyncpg.Connection, *, owner_id: str, agent_id: str,
                             expires_at: datetime | None, ip: str | None = None,
                             user_agent: str | None = None) -> str:
    """Replace the agent's token (G7). Returns the new plaintext."""
    async with conn.transaction():
        agent = await _own_agent(conn, owner_id, agent_id)
        if not agent["is_active"]:
            raise AgentRefused("inactive", "Agent is deactivated.")
        if agent["issuer"]:
            raise AgentRefused("issuer_agent",
                               "This agent signs in with its issuer's credential, "
                               "not an ocellio token.")
        revoked = await revoke_all_personal_tokens(conn, str(agent["id"]))
        scope = Scope(permission=agent["ceiling_permission"] or "write",  # type: ignore[arg-type]
                      contexts=list(agent["ceiling_contexts"] or []) or None,
                      kinds=list(agent["ceiling_kinds"] or []) or None)
        plaintext = generate_personal_token()
        tok = await create_personal_token(
            conn, user_id=str(agent["id"]), token_hash=hash_token(plaintext),
            scope=scope, label=AGENT_TOKEN_LABEL, expires_at=expires_at)
        await record_auth_event(
            conn, event_type="token_issued", user_id=str(agent["id"]), actor=str(owner_id),
            ip=ip, user_agent=user_agent, source="web",
            detail={"token_id": str(tok["id"]), "label": AGENT_TOKEN_LABEL,
                    "permission": scope.permission, "via": "agent_rotate",
                    "revoked": revoked,
                    "expires_at": expires_at.isoformat() if expires_at else None})
    return plaintext


async def deactivate_agent(conn: asyncpg.Connection, *, owner_id: str, agent_id: str,
                           ip: str | None = None, user_agent: str | None = None) -> bool:
    """Switch the agent off for good and revoke its token. False if already off."""
    async with conn.transaction():
        agent = await _own_agent(conn, owner_id, agent_id)
        if not agent["is_active"]:
            return False
        await conn.execute("UPDATE users SET is_active = false, updated_at = now() "
                           "WHERE id = $1", agent["id"])
        revoked = await revoke_all_personal_tokens(conn, str(agent["id"]))
        await record_auth_event(
            conn, event_type="user_deactivated", user_id=str(agent["id"]),
            actor=str(owner_id), ip=ip, user_agent=user_agent, source="web",
            detail={"via": "owner", "revoked_tokens": revoked})
    return True


async def list_agents(conn: asyncpg.Connection, owner_id: str) -> list[dict[str, Any]]:
    """The owner's agents with their active token (last use, expiry, warning)."""
    rows = await conn.fetch(
        "SELECT u.id, u.name, u.is_active, u.ceiling_permission, u.ceiling_contexts, "
        "       u.ceiling_kinds, u.created_at, u.issuer, u.subject, t.last_used_at, "
        "       t.expires_at, "
        "       t.created_at AS token_created_at "
        "  FROM users u LEFT JOIN LATERAL ("
        "       SELECT last_used_at, expires_at, created_at FROM personal_tokens "
        "        WHERE user_id = u.id AND revoked_at IS NULL "
        "          AND (expires_at IS NULL OR expires_at > now()) "
        "        ORDER BY created_at DESC LIMIT 1) t ON true "
        " WHERE u.principal_type = 'agent' AND u.owner_id = $1 "
        " ORDER BY u.is_active DESC, lower(u.name)", _uuid(owner_id))
    warn_at = datetime.now(timezone.utc) + timedelta(days=EXPIRY_WARN_DAYS)
    out = []
    for r in rows:
        d = dict(r)
        d["id"] = str(r["id"])
        d["has_token"] = r["token_created_at"] is not None
        d["expiring_soon"] = bool(r["expires_at"] and r["expires_at"] <= warn_at)
        out.append(d)
    return out
