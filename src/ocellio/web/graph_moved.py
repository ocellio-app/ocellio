"""Graph sidebar „Was sich bewegt hat" (spec §5.6, a47). Read-only.

The same feed groups as in the Puls (ONE resolution ``resolve_events`` +
``condense``), filtered to „new since the marker" — without a marker (or with
one older than 14 days) the whole window, like the new dot and tile badge.
The marker is only read (Puls v3 B1: only /pulse advances it). Secrets
are already gone in ``resolve_events``; the row names only titles that are
visible there.

Per group, the node that a click in the graph selects: the first entry,
for a link its source, for a push the project (commits appear in the feed
as a push row, not as nodes). Only active nodes count (review a47): the
feed keeps the history of archived nodes, the graph does not show them —
such a row has no click target (``node_id`` None).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import asyncpg

from ocellio.web import timefmt
from ocellio.web.i18n import gettext as _
from ocellio.web.pages import _relative
from ocellio.web.pulse_data import (
    condense,
    marker_since,
    read_pulse_seen,
    resolve_events,
    verb_text,
)

MOVED_CAP = 40


def _verb(type_group: str, count: int) -> str:
    return verb_text(type_group, count)


def _targets(g: dict[str, Any]) -> list[str]:
    if g["type_group"] == "pushed":
        return [g["project_id"]] if g["project_id"] else []
    seen: list[str] = []
    for item in g["items"]:
        if item["target_id"] not in seen:
            seen.append(item["target_id"])
    return seen


def moved_rows(groups: Sequence[dict[str, Any]], *, since: datetime | None,
               now: datetime, active: set[str] | None = None,
               ) -> tuple[list[dict[str, Any]], int]:
    """(Rows of the new groups, at most ``MOVED_CAP``; number of further ones).
    ``since`` is the effective marker. Time: relative on the Berlin day of
    ``now`` („vor 2 Std"), otherwise „gestern 16:30" / „27.09. 16:30".
    ``active``: ids of the active nodes among the targets — only they become
    a click target (None: all, for pure shape tests)."""
    today = timefmt.local_day(now)
    new = [g for g in groups if since is None or g["latest_at"] > since]
    rows = []
    for g in new[:MOVED_CAP]:
        targets = [t for t in _targets(g) if active is None or t in active]
        at = g["latest_at"]
        rows.append({
            "type_group": g["type_group"], "actor_label": g["actor_label"],
            "verb": _verb(g["type_group"], g["count"]),
            "title": g["items"][0]["title"] if g["items"] else "",
            "more_n": g["count"] - 1,
            "project_id": g["project_id"], "project_title": g["project_title"],
            "pj_idx": g["pj_idx"],
            "rel": (_relative(at, now) if timefmt.local_day(at) == today
                    else timefmt.fmt_when(at, now=now)),
            "at": timefmt.iso(at),
            "node_id": targets[0] if targets else None, "node_ids": targets})
    return rows, max(0, len(new) - MOVED_CAP)


async def moved(conn: asyncpg.Connection, user_id: str) -> dict[str, Any]:
    """Response of ``/api/graph/moved``: ``since`` (ISO or None), ``label``
    („Seit deinem letzten Besuch …" / „Letzte 14 Tage"), ``groups``,
    ``hidden_n``."""
    events, _projects = await resolve_events(conn)
    now = await conn.fetchval("SELECT now()")
    since = marker_since(await read_pulse_seen(conn, user_id), now)
    groups = condense(events)
    ids = list({t for g in groups for t in _targets(g)})
    active = {str(r["id"]) for r in await conn.fetch(
        "SELECT id FROM nodes WHERE id = ANY($1::uuid[]) AND status = 'active'", ids)}
    rows, hidden = moved_rows(groups, since=since, now=now, active=active)
    label = (_("Since your last visit %(when)s") % {"when": timefmt.fmt_when(since, now=now)}
             if since is not None else _("Last 14 days"))
    return {"since": timefmt.iso(since) if since is not None else None,
            "label": label, "groups": rows, "hidden_n": hidden}
