"""
ocellio.auth.scope — Scope, AuthContext, and scope enforcement helpers.

Design constraints (locked auth contracts):
- Scope is a frozen dataclass: {permission: 'read'|'write'|'admin',
  contexts: list[str]|None, kinds: list[str]|None}.
  None means unrestricted; an empty list means the same, in every path
  (task 16950805 — enforcement goes through check_context/check_kind/
  kind_in_scope or a truthiness test, never `is not None`).
- AuthContext carries identity alongside the resolved scope:
  {scope, user_id, actor_id, token_kind}.
  actor_id is passed as actor= to core write commands.
- is_secret_kind routes through canonical_key (AUTH-3 fix):
  any surface form that canonicalises to 'secret' is treated as secret.
- is_skill_kind / is_admin_user (ADR-AZ 06aca125): skills and agent bindings
  are written only by an admin user — users.is_admin AND is_active of the user
  behind the credential, never the credential's permission.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from ocellio.canon.canonical_key import canonical_key as _ck

if TYPE_CHECKING:
    import asyncpg

Permission = Literal["read", "write", "admin"]


@dataclass(frozen=True)
class Scope:
    """
    Auth-agnostic scope attached to every resolved credential.

    permission: the broadest operation level the token permits.
    contexts:   restrict access to these context namespaces; None = unrestricted.
    kinds:      restrict access to these entity kinds; None = unrestricted.
    """

    permission: Permission
    contexts: list[str] | None = field(default=None)
    kinds: list[str] | None = field(default=None)

    def is_admin(self) -> bool:
        return self.permission == "admin"

    def can_write(self) -> bool:
        return self.permission in ("write", "admin")

    def opens_web_session(self) -> bool:
        """True if a credential with this scope may start a web login.

        The web session itself is always unrestricted (web/deps
        load_auth_context: no context/kind limit, write or admin). A token
        limited to contexts or kinds, or to read, would drop that limit by
        entering it, so it stays an MCP credential (a48, task 06abd441).
        Empty lists count as unrestricted, as everywhere (task 16950805).
        """
        return self.can_write() and not self.contexts and not self.kinds


@dataclass(frozen=True)
class AuthContext:
    """
    Resolved authentication context injected into every route that requires auth.

    scope:       the Scope parsed from the credential.
    user_id:     UUID str of the authenticated user.
    actor_id:    string passed as actor= to core write commands (usually == user_id,
                 but can differ for service/bot tokens).
    token_kind:  "pt" | "ot" | "session" | "share" | "issuer"
    token_id:    id of the personal_tokens / oauth_access_tokens row behind a
                 pt_/ot_ bearer (a51, audit), None for sessions and shares.
    """

    scope: Scope
    user_id: str
    actor_id: str
    token_kind: str
    token_id: str | None = None
    client_id: str | None = None   # OAuth client behind an ot_ bearer (stable over refreshes)
    principal_type: str = "human"  # AO1/AO2: "human" | "agent"
    setup_id: str | None = None    # koseki S1-07: the issuer's setup behind the credential
    display_name: str | None = None  # web sessions: the account name for the menu (Menu A)

    def opens_web_session(self) -> bool:
        """AO2 (ADR-AO §3.3): an agent never gets a web session, whatever
        its scope; a human only with an unrestricted write scope."""
        return self.principal_type == "human" and self.scope.opens_web_session()


class ScopeError(Exception):
    """Raised when a request is blocked by scope enforcement."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Enforcement helpers
# ---------------------------------------------------------------------------


def require_write(scope: Scope) -> None:
    """Raise ScopeError if the scope is read-only."""
    if not scope.can_write():
        raise ScopeError(
            "scope_read_only",
            "this token has read-only permission and cannot perform write operations",
        )


def check_context(scope: Scope, context: str | None, *, shown: str | None = None) -> None:
    """
    Raise ScopeError if *context* is not permitted by the token.

    Rules:
    - context arg is None  →  always passes (no context filter applied by caller).
    - scope.contexts is None or []  →  unrestricted, always passes.
    - otherwise: context must be in scope.contexts.

    *shown* is the value the error names (default: *context*). A caller that
    checks a RESOLVED value passes the raw argument here: naming the resolved
    value would tell a restricted token whether a surface form resolves to an
    existing foreign context and how it is spelled (ADR 2026-07-02).
    """
    if context is None:
        return
    if not scope.contexts:  # None or empty list = unrestricted
        return
    if context not in scope.contexts:
        allowed = ", ".join(scope.contexts)
        named = context if shown is None else shown
        raise ScopeError(
            "scope_context_denied",
            f'token not allowed in context "{named}" (allowed: {allowed})',
        )


def kind_in_scope(scope: Scope, kind: str | None) -> bool:
    """
    Return True if a node of *kind* lies inside the token's kind scope.

    The one place that decides kind-scope membership (task 16950805). Before,
    several read paths tested `scope.kinds is not None` and read [] as
    "nothing readable", while check_kind read it as unrestricted — a token
    that could write every kind but read none.

    - kind is None (a kind-less node)  →  inside.
    - scope.kinds is None or []  →  unrestricted, inside.
    - otherwise: kind must be in scope.kinds.

    Tools that act on an EXISTING node branch on this predicate and answer a
    miss exactly like a missing node (not_found): a permission_denied would
    confirm the id to a token that cannot even read it.
    """
    if kind is None or not scope.kinds:  # None or empty list = unrestricted
        return True
    return kind in scope.kinds


def check_kind(scope: Scope, kind: str | None, *, shown: str | None = None) -> None:
    """
    Raise ScopeError if *kind* is not permitted by the token.

    Membership as in kind_in_scope; *shown* as in check_context.
    """
    if kind_in_scope(scope, kind):
        return
    allowed = ", ".join(scope.kinds or ())
    named = kind if shown is None else shown
    raise ScopeError(
        "scope_kind_denied",
        f'token not allowed for kind "{named}" (allowed: {allowed})',
    )


# ---------------------------------------------------------------------------
# Secret-gating (AUTH-3 fix)
# ---------------------------------------------------------------------------


def is_secret_kind(kind: str | None) -> bool:
    """
    Return True if *kind* canonicalises to 'secret'.

    Catches surface variants like 'SECRET', 'Secret', 'se-cret', 'sec ret', etc.
    None and empty string are never secret.
    """
    if not kind:
        return False
    return _ck(kind) == "secret"


def is_skill_kind(kind: str | None) -> bool:
    """
    Return True if *kind* canonicalises to 'skill' (ADR-AZ 06aca125 §5.2).

    Skills are operating rules for agents, so writing one needs an admin user.
    Catches surface variants like 'Skill', 'SKILL', 's-kill'. None and the
    empty string are never skill.
    """
    if not kind:
        return False
    return _ck(kind) == "skill"


AGENT_BINDING_KEY = "agent_user_id"


def has_agent_binding(properties: Any) -> bool:
    """
    ADR-AZ 06aca125 §5.1: a node carries an agent binding when its properties
    are an object holding the key agent_user_id — with any value, null
    included. Properties that are not an object carry none.
    """
    return isinstance(properties, dict) and AGENT_BINDING_KEY in properties


def agent_binding_sql(alias: str | None = None) -> str:
    """has_agent_binding as a SQL predicate on ``properties`` (``alias.properties``
    with an alias). jsonb_typeof guards the ``?`` operator, which on an array
    would also match a string element."""
    col = f"{alias}.properties" if alias else "properties"
    return f"(jsonb_typeof({col}) = 'object' AND {col} ? '{AGENT_BINDING_KEY}')"


async def is_admin_user(conn: asyncpg.Connection, user_id: object) -> bool:
    """
    users.is_admin AND users.is_active for *user_id* — one PK lookup. A value
    that is no UUID ('curator', 'webhook:…', None), or a user that is missing
    or inactive, is not an admin user (fail closed).
    """
    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError, AttributeError):
        return False
    row = await conn.fetchrow(
        "SELECT is_admin, is_active FROM users WHERE id = $1", uid)
    return bool(row and row["is_admin"] and row["is_active"])


def not_secret_sql(alias: str | None = None) -> str:
    """
    SQL approximation of is_secret_kind as a WHERE predicate on ``kind``
    (``alias.kind`` with an alias): strip non-alphanumerics, lowercase, compare
    with 'secret'. Only a pre-filter so LIMIT and counts apply to visible rows —
    is_secret_kind in Python stays the authoritative check (canonical_key has no
    exact SQL equivalent). One definition for every SQL surface (audit F073).
    """
    col = f"{alias}.kind" if alias else "kind"
    return (f"NOT ({col} IS NOT NULL AND "
            f"lower(regexp_replace({col}, '[^a-z0-9]', '', 'gi')) = 'secret')")


def reject_secret_kind(kind: str | None) -> None:
    """Raise ScopeError if the kind is (or canonicalises to) secret."""
    if is_secret_kind(kind):
        raise ScopeError(
            "kind_secret_blocked",
            "secret entities cannot be accessed via this endpoint",
        )


def filter_secrets(nodes: list[dict]) -> list[dict]:
    """Remove secret nodes from a result list (for MCP read responses)."""
    return [n for n in nodes if not is_secret_kind(n.get("kind"))]
