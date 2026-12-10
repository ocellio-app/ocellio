"""
ocellio.auth.scope_canon — canonicalize token scope values at creation time.

ADR 2026-07-02 ("Token-Scopes sind kanonisch"): nodes are persisted under the
RESOLVED canonical context/kind, and every read-path check compares against
that stored value. A scope entry that is only a surface variant ("ACME Labs"
for canonical "acme-labs") therefore locks its token out of its own nodes.
Credentials are canonicalized once, when they are created (and by the
ops.canonicalize_scopes backfill), so enforcement stays a plain membership
test in auth/scope.py — no DB lookup per request.

Policy (owner, 2026-09-29):
- resolve_label layer 1/2 (key collision, alias) → the canonical value.
- layer 3/4 (near match, unknown value) → kept verbatim, reported as a hint.
  A token may legitimately be minted for a context that has no nodes yet.
- Blank entries (and a NULL element of a stored array) are rejected, never
  dropped: dropping could shrink a restricted list to [], and auth/scope.py
  (check_context/check_kind) reads [] as UNRESTRICTED.
- [] → None at creation (auth/scope.py: same meaning — unrestricted in every
  path since task 16950805; the forms send None anyway); None stays None.
  The backfill (ops.canonicalize_scopes) still leaves a STORED [] alone and
  reports it: it never rewrites a credential without review.
- Duplicates after mapping are removed with stable order, so a non-empty list
  can never become empty.

Kept separate from auth/scope.py so that module stays free of DB access.
"""
from __future__ import annotations

from typing import Literal

import asyncpg

from ocellio.auth.scope import Scope
from ocellio.canon.resolve import Hint, resolve_label

LabelScope = Literal["context", "kind"]


class InvalidScopeValue(ValueError):
    """A scope value is empty, whitespace-only or not a string (callers map
    this to 422; the backfill skips the row)."""


async def canonicalize_value(
    conn: asyncpg.Connection, label_scope: LabelScope, value: str | None,
) -> tuple[str, list[Hint]]:
    """Resolve one context/kind value to its canonical form.

    strict=True for both namespaces: an unknown kind is as noteworthy for the
    person minting a credential as an unknown context (resolve_label only adds
    the 'new_value' hint; it never writes).

    None is rejected like a blank: a stored text[] can hold a NULL element
    (manual SQL), and the backfill must skip such a row, not crash the start."""
    if not isinstance(value, str):
        raise InvalidScopeValue(f"{label_scope} value in scope is not a string: {value!r}")
    surface = value.strip()
    if not surface:
        raise InvalidScopeValue(f"empty {label_scope} value in scope")
    result = await resolve_label(conn, label_scope, surface, strict=True)
    return result.canonical, list(result.hints)


async def canonicalize_values(
    conn: asyncpg.Connection, label_scope: LabelScope, values: list[str] | None,
) -> tuple[list[str] | None, list[Hint]]:
    """Canonicalize a scope list; see the module docstring for the policy."""
    if not values:
        return None, []
    canonical: list[str] = []
    hints: list[Hint] = []
    for value in values:
        mapped, value_hints = await canonicalize_value(conn, label_scope, value)
        hints.extend(value_hints)
        if mapped not in canonical:
            canonical.append(mapped)
    return canonical, hints


async def canonicalize_scope(
    conn: asyncpg.Connection, scope: Scope,
) -> tuple[Scope, list[Hint]]:
    """Return *scope* with canonical contexts/kinds plus the resolve hints."""
    contexts, context_hints = await canonicalize_values(conn, "context", scope.contexts)
    kinds, kind_hints = await canonicalize_values(conn, "kind", scope.kinds)
    return (Scope(permission=scope.permission, contexts=contexts, kinds=kinds),
            context_hints + kind_hints)
