"""
ocellio.mcp.enforcement — per-tool scope enforcement helpers (S2-D Task 2).

These helpers wrap ocellio.auth.scope to translate ScopeError and
domain-specific conditions into the MCP error types used by tool handlers.

Design rules (locked S2-D contracts):
- Every tool that reads data calls require_read(scope) first.
- Every tool that writes data calls require_write(scope) first.
- Admin-only operations (e.g. write a secret node) call require_admin(scope).
- check_context and check_kind forward to auth.scope equivalents but raise
  McpPermissionError instead of ScopeError so tool handlers get a uniform
  exception type.
- kind_in_scope is the predicate behind check_kind for tools that act on an
  existing node: a node outside the kind scope is answered like a missing one
  (not_found), so the answer is no existence oracle (task 16950805).
- node_visible is the get_entity gate (secret, context, kind) as a predicate
  for answers that carry objects the caller did not name itself.
- is_secret delegates to auth.scope.is_secret_kind (canonical_key-aware).
- secret_filter_nodes silently removes secret nodes from result lists.
"""
from __future__ import annotations

from ocellio.auth.scope import (
    AuthContext,
    Scope,
    ScopeError,
    filter_secrets,
    is_secret_kind,
    not_secret_sql,
)
from ocellio.auth.scope import (
    check_context as _scope_check_context,
)
from ocellio.auth.scope import (
    check_kind as _scope_check_kind,
)
from ocellio.auth.scope import (
    kind_in_scope as _scope_kind_in_scope,
)
from ocellio.auth.scope import (
    require_write as _scope_require_write,
)

# ---------------------------------------------------------------------------
# MCP error types
# ---------------------------------------------------------------------------


class McpAuthError(Exception):
    """Raised when a request has no valid bearer token (maps to -32001).

    domain_code: the error code of the tool result — auth_invalid, or for an
    identity issuer issuer_unavailable / name_conflict (koseki S1-07)."""

    def __init__(self, message: str = "", *, domain_code: str = "auth_invalid") -> None:
        super().__init__(message)
        self.domain_code = domain_code


class McpPermissionError(Exception):
    """Raised when the token lacks the required scope (maps to -32003)."""


class McpNotFoundError(Exception):
    """Raised when an entity is not found (or is secret and hidden) (-32002)."""


class McpVersionConflictError(Exception):
    """Raised on optimistic-lock version mismatch (-32004)."""

    def __init__(self, entity_id: str, current: int, expected: int) -> None:
        super().__init__(
            f"version_conflict: {entity_id} is at {current}, you sent {expected}"
        )
        self.entity_id = entity_id
        self.current = current
        self.expected = expected


class McpInvalidInputError(Exception):
    """Raised when required fields are missing or malformed (-32600)."""


# ---------------------------------------------------------------------------
# Enforcement helpers
# ---------------------------------------------------------------------------


def require_read(scope: Scope) -> None:
    """Raise McpPermissionError if the scope does not allow reads."""
    if scope.permission not in ("read", "write", "admin"):
        raise McpPermissionError("read permission required")


def require_write(scope: Scope) -> None:
    """Raise McpPermissionError if the scope is read-only."""
    try:
        _scope_require_write(scope)
    except ScopeError as exc:
        raise McpPermissionError(str(exc)) from exc


def require_admin(scope: Scope) -> None:
    """Raise McpPermissionError if the scope is not admin."""
    if scope.permission != "admin":
        raise McpPermissionError("admin permission required")


def check_context(scope: Scope, ctx: str | None, *, shown: str | None = None) -> None:
    """
    Raise McpPermissionError if ctx is outside the token's allowed contexts.

    Passes through None context (no filter applied by caller) and None/empty
    scope.contexts (unrestricted token). *shown*: the value the error names
    (see auth.scope.check_context).
    """
    try:
        _scope_check_context(scope, ctx, shown=shown)
    except ScopeError as exc:
        raise McpPermissionError(str(exc)) from exc


def check_kind(scope: Scope, kind: str | None, *, shown: str | None = None) -> None:
    """
    Raise McpPermissionError if kind is outside the token's allowed kinds.
    *shown*: the value the error names (see auth.scope.check_context).
    """
    try:
        _scope_check_kind(scope, kind, shown=shown)
    except ScopeError as exc:
        raise McpPermissionError(str(exc)) from exc


def kind_in_scope(scope: Scope, kind: str | None) -> bool:
    """
    Return True if a node of *kind* lies inside the token's kind scope
    (None and [] = unrestricted; see auth.scope.kind_in_scope).

    For tools acting on an existing node: on False they answer not_found,
    the same envelope as a missing node — never permission_denied, which
    would be an existence oracle.
    """
    return _scope_kind_in_scope(scope, kind)


def node_visible(scope: Scope, kind: str | None, context: str) -> bool:
    """
    Return True if the token may see a node of *kind* in *context* — the
    get_entity gate as a predicate: a secret for a non-admin, a context or a
    kind outside the scope → False.

    For answers that carry a node or edge the caller did not name itself (an
    idempotent replay of someone else's key, the targets of a curator
    proposal): on False the tool answers as if the object were not there.
    """
    if is_secret_kind(kind) and scope.permission != "admin":
        return False
    try:
        _scope_check_context(scope, context)
    except ScopeError:
        # Only the boolean matters here; the caller builds its own answer,
        # which must not name the foreign context.
        return False
    return _scope_kind_in_scope(scope, kind)


def peer_visible_sql(scope: Scope, peer: str, params: list) -> str:
    """SQL condition: the node aliased *peer* is one the token may see — the
    get_entity gate as SQL (no secret without admin, context and kind inside
    the scope). Appends its parameters to *params* (task 06abbcea: edge
    filters, neighbour lists and lint counts must not count hidden nodes,
    or they confirm that an edge to one exists). An approximation for LIMIT
    and counts; callers that return nodes keep the Python checks."""
    conds = []
    if scope.permission != "admin":
        conds.append(not_secret_sql(peer))
    if scope.contexts:
        params.append(list(scope.contexts))
        conds.append(f"{peer}.context = ANY(${len(params)}::text[])")
    if scope.kinds:
        params.append(list(scope.kinds))
        conds.append(f"{peer}.kind = ANY(${len(params)}::text[])")
    return " AND ".join(conds) or "TRUE"


def peer_join(node_col: str, peer: str = "p") -> str:
    """JOIN of an edge alias e with the node on its other end, seen from
    *node_col* (e.g. "n.id")."""
    return (f"JOIN nodes {peer} ON {peer}.id = "
            f"CASE WHEN e.src_id = {node_col} THEN e.dst_id ELSE e.src_id END")


def scoped_idempotency_key(user_id: str, key: str | None) -> str | None:
    """The stored form of an MCP idempotency key: per user (task 06aca800,
    the owner, 2026-11-27: "prefix the key per user"). Keys used to be global, so one
    caller could spend another's key (a later write of the same key was
    answered as a replay and not executed) and claim the gh:/src: keys of
    the GitHub and webhook pushes (task 06abbd0f). With the prefix a key
    replays only the same user's own write, and the hook namespaces are out
    of reach, like /hooks/generic's src:<source>: prefix."""
    return f"mcp:{user_id}:{key}" if key else None


def is_secret(kind: str | None) -> bool:
    """Return True if kind canonicalises to 'secret'. No DB call."""
    return is_secret_kind(kind)


def secret_filter_nodes(nodes: list[dict]) -> list[dict]:
    """
    Remove secret nodes from a result list (canonical_key-aware).

    Applies to context_load, search_entities, get_related peer lists.
    The removal is silent — no error, no count — the agent simply does not
    see secret nodes unless it holds an admin token and calls get_entity.
    """
    return filter_secrets(nodes)


# ---------------------------------------------------------------------------
# Uniform error envelope
# ---------------------------------------------------------------------------


def make_error_result(domain_code: str, message: str, data: dict | None = None) -> dict:
    """
    Build a uniform error envelope for tool results.

    Returns a dict with an ``"error"`` key whose value matches the S2-D
    error taxonomy (§8 of the spec).

    MCP code mapping::

        auth_missing / auth_invalid  → -32001
        permission_denied            → -32003
        not_found                    → -32002
        version_conflict             → -32004
        invalid_input                → -32600
        internal_error               → -32603

    Tool handlers catch domain exceptions and call this helper to produce a
    structured result rather than letting the MCP SDK format the raw exception
    text.  This keeps error shapes stable for agent-side error handling.
    """
    _code_map = {
        "auth_missing": -32001,
        "auth_invalid": -32001,
        "issuer_unavailable": -32006,   # identity issuer down or misconfigured (503)
        "name_conflict": -32003,        # issuer agent's name held by an own account
        "permission_denied": -32003,
        "context_out_of_scope": -32003,
        "kind_out_of_scope": -32003,
        "not_found": -32002,
        "version_conflict": -32004,
        "invalid_input": -32600,
        "invalid_operation": -32005,
        "internal_error": -32603,
    }
    code = _code_map.get(domain_code, -32603)
    error: dict = {"code": code, "message": f"{domain_code}: {message}", "domain_code": domain_code}
    if data:
        error["data"] = data
    return {"error": error}
