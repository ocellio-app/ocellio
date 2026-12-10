class DomainError(Exception):
    code = "domain_error"


class NotFound(DomainError):
    code = "not_found"


class VersionConflict(DomainError):
    code = "version_conflict"

    def __init__(self, entity_id, current, expected):
        super().__init__(
            f"version_conflict: {entity_id} is at {current}, you sent {expected}"
        )
        self.entity_id, self.current, self.expected = entity_id, current, expected


class InvalidOperation(DomainError):
    code = "invalid_operation"


class IdempotencyKeyReused(InvalidOperation):
    """The idempotency key already belongs to a different operation.

    Keys are global (event_store.append_event dedupes across every actor and
    op), so a reused key can point at anything. The one message for it lives
    here: the core raises it on a cross-op collision, and the MCP tools
    answer with it when a replay would hand back a node or edge the token
    cannot read — both cases must read the same, or the difference would
    tell a caller that a hidden object sits behind the key."""

    def __init__(self, key: str | None) -> None:
        super().__init__(
            f"idempotency_key {key!r} was already used for a different "
            "operation; use a fresh key")


class PermissionDenied(InvalidOperation):
    """A permission/authorization refusal (e.g. AUTH-3: mutating a secret node, or
    confirming a schema alias, requires admin). Subclasses InvalidOperation so existing
    handlers still catch it, but carries its own code so agent-facing surfaces map it to
    `permission_denied` (a permanent refusal) rather than a transient apply error."""
    code = "permission_denied"
