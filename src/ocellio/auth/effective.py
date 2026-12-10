"""
ocellio.auth.effective — the one place that computes what a credential may do
(ADR-AO 06aef45b §3.2, AO2).

    permission_eff = min(token, role of principal, ceiling of principal,
                         role of owner, ceiling of owner); an agent at most write
    contexts_eff   = token ∩ ceiling principal ∩ ceiling owner
    kinds_eff      = token ∩ ceiling principal ∩ ceiling owner

NULL (and, for the token, an empty list — task 16950805) is the neutral
element: "no limit". An EMPTY INTERSECTION of real limits is never
"unrestricted": it denies the credential (EffectiveDenied).

Active check: the principal must be active; an agent additionally needs an
active owner (E4: owner off ⇒ agents off at once, dynamically).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ocellio.auth.scope import Scope

_RANK = {"read": 0, "write": 1, "admin": 2}


class EffectiveDenied(Exception):
    """The credential is valid but may do nothing (code names why).

    status: 403 for scope_empty (known credential, no rights left), 401 for
    an inactive principal or owner (the credential no longer counts)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = 403 if code == "scope_empty" else 401


def _min_perm(*perms: str | None) -> str:
    present = [p for p in perms if p is not None]
    return min(present, key=_RANK.__getitem__)


def _limit(value: Any) -> list[str] | None:
    """A limit as a list; None/empty = no limit."""
    if not value:
        return None
    return list(value)


def _intersect(*limits: list[str] | None) -> list[str] | None:
    """Intersection in the order of the first real limit (the token's when it
    has one), duplicates dropped."""
    real = [lim for lim in limits if lim is not None]
    if not real:
        return None
    rest = [set(lim) for lim in real[1:]]
    out = list(dict.fromkeys(v for v in real[0] if all(v in r for r in rest)))
    if not out:
        raise EffectiveDenied("scope_empty")
    return out


def _role_cap(principal: Mapping[str, Any]) -> str:
    """What the role allows: admin only for an admin human, an agent at most
    write (E1)."""
    if principal.get("principal_type") == "agent":
        return "write"
    return "admin" if principal.get("is_admin") else "write"


def effective_scope(token: Scope, principal: Mapping[str, Any],
                    owner: Mapping[str, Any] | None) -> Scope:
    """Clamp *token* to principal and owner. Raises EffectiveDenied."""
    if not principal.get("is_active"):
        raise EffectiveDenied("principal_inactive")
    is_agent = principal.get("principal_type") == "agent"
    if is_agent:
        if owner is None:
            raise EffectiveDenied("owner_missing")
        if not owner.get("is_active"):
            raise EffectiveDenied("owner_inactive")
    chain = [principal] + ([owner] if is_agent and owner is not None else [])

    permission = _min_perm(
        token.permission,
        *(_role_cap(p) for p in chain),
        *(p.get("ceiling_permission") for p in chain),
    )
    contexts = _intersect(_limit(token.contexts),
                          *(_limit(p.get("ceiling_contexts")) for p in chain))
    kinds = _intersect(_limit(token.kinds),
                       *(_limit(p.get("ceiling_kinds")) for p in chain))
    return Scope(permission=permission, contexts=contexts, kinds=kinds)  # type: ignore[arg-type]


PRINCIPAL_SQL = """
SELECT u.id, u.principal_type, u.is_admin, u.is_active, u.owner_id,
       u.ceiling_permission, u.ceiling_contexts, u.ceiling_kinds,
       o.principal_type AS o_principal_type, o.is_admin AS o_is_admin,
       o.is_active AS o_is_active, o.ceiling_permission AS o_ceiling_permission,
       o.ceiling_contexts AS o_ceiling_contexts, o.ceiling_kinds AS o_ceiling_kinds
  FROM users u LEFT JOIN users o ON o.id = u.owner_id
 WHERE u.id = $1::uuid
"""


def split_principal_row(row: Mapping[str, Any]) -> tuple[dict, dict | None]:
    """PRINCIPAL_SQL row → (principal, owner or None)."""
    principal = {k: row[k] for k in ("principal_type", "is_admin", "is_active",
                                     "ceiling_permission", "ceiling_contexts",
                                     "ceiling_kinds")}
    if row["owner_id"] is None:
        return principal, None
    owner = {k: row["o_" + k] for k in ("principal_type", "is_admin", "is_active",
                                        "ceiling_permission", "ceiling_contexts",
                                        "ceiling_kinds")}
    return principal, owner


async def may_open_web_session(conn, user_id: object) -> bool:
    """AO2 (ADR-AO §3.3): only an active human whose ceiling the web can honour
    gets a web session. The web session is unrestricted by design (web/deps
    load_auth_context), so a human with a context/kind/read ceiling stays on
    MCP — like a restricted token (Scope.opens_web_session). An agent never."""
    try:
        row = await conn.fetchrow(
            "SELECT principal_type, is_active, ceiling_permission, ceiling_contexts, "
            "ceiling_kinds FROM users WHERE id = $1::uuid", str(user_id))
    except Exception:  # noqa: BLE001 — malformed id: fail closed
        return False
    return bool(
        row is not None and row["is_active"] and row["principal_type"] == "human"
        and row["ceiling_permission"] in (None, "write", "admin")
        and not row["ceiling_contexts"] and not row["ceiling_kinds"])


async def principal_usable(conn, user_id: object) -> bool:
    """AO4: may new credentials still be minted for *user_id*? False for an
    unknown or inactive principal and for an agent without an active owner
    (the same rule effective_scope applies on every request)."""
    try:
        row = await conn.fetchrow(PRINCIPAL_SQL, str(user_id))
    except Exception:  # noqa: BLE001 — malformed id: fail closed
        return False
    if row is None:
        return False
    principal, owner = split_principal_row(row)
    try:
        effective_scope(Scope(permission="read", contexts=None, kinds=None),
                        principal, owner)
    except EffectiveDenied:
        return False
    return True
