from uuid import UUID
from uuid_extensions import uuid7  # provided by the `uuid7` package


def new_id() -> UUID:
    """Time-sortable UUIDv7 — gives append-only events a natural order."""
    return uuid7()
