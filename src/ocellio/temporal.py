"""Shared point-in-time (as_of) helpers for edge reads.

One clause, every surface: the web entity page, /api/graph (global + ego)
and — by design — the future MCP get_related as_of (parity wave 1 #4) all
filter edges through the same predicate, so time travel means the same
thing everywhere.
"""
from __future__ import annotations

from datetime import datetime, timezone


def parse_as_of(value: str | None) -> datetime | None:
    """ISO date or datetime → tz-aware datetime (naive treated as UTC).
    Anything unparseable means 'no time travel' — callers fall back to now."""
    if not value:
        return None
    # Query-string leniency: an unencoded '+00:00' offset arrives as ' 00:00'
    # (plus decodes to space). With a 'T' date/time separator present, a
    # space can only be that mangled plus — without one, the space may be
    # the legitimate ISO separator and stays untouched.
    value = value.strip()
    if "T" in value and " " in value:
        value = value.replace(" ", "+")
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def edges_active_clause(param: str, alias: str = "e") -> str:
    """SQL predicate: edge is active at the timestamptz bound to `param`,
    or currently active when that parameter is NULL. Lets one query serve
    both the live view and time travel without branching the SQL."""
    return (f"(({param}::timestamptz IS NULL AND {alias}.valid_to IS NULL) OR "
            f"({param}::timestamptz IS NOT NULL AND {alias}.valid_from <= {param} "
            f"AND ({alias}.valid_to IS NULL OR {alias}.valid_to > {param})))")
