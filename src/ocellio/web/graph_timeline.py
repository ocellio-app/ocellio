"""Time travel of the graph (pulse v3 B7, spec §5.6, a47). Read-only.

The slider has 14 day stages: 0 = 13 days ago … 13 = now. Stage k stands
for the end of its Berlin calendar day (ADR N7): ``at`` is the midnight
after it, the client shows an edge if ``valid_from < at`` and it was still
running at ``at`` (``valid_to`` empty or ``>= at``) — the same cut as
``as_of = at - ε``. The last stage is ``now`` and shows only edges without
``valid_to``. Labels come from ``timefmt`` (the only date source).

The stages run client-side over the edge fields ``valid_from``/
``valid_to`` instead of 14 ``as_of`` requests. For that, ``/api/graph``
with ``?timeline=1`` additionally returns the edges that ended in the last
14 days (``ended_edges``); secret, status and context filters apply
as always via the node set of the response (graph_payload.append_edges).
In ego mode (``?focus=``) the neighbourhood additionally runs over the
edges of the window (``window_edges``, review a47): stage k shows what is
reachable from the focus over the edges of this stage — like ``as_of`` at that
point in time, so also an earlier neighbour whose only edge ended in the
window. Known limit as with the as_of path: a revoked edge reactivated by a
revert carries ``valid_to = NULL`` again and appears throughout.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import asyncpg

from ocellio.temporal import parse_as_of
from ocellio.web import timefmt
from ocellio.web.i18n import gettext as _

STAGES = 14
WINDOW_DAYS = 14

# Columns of every edge read of /api/graph (also api.py).
EDGE_COLS = "e.id, e.src_id, e.dst_id, e.label, e.created_at, e.valid_from, e.valid_to"

_ENDED_SQL = f"""
SELECT {EDGE_COLS}
  FROM edges e
 WHERE e.valid_to IS NOT NULL
   AND e.valid_to > now() - make_interval(days => $1)
"""



def window_pred(param: str) -> str:
    """SQL predicate over alias ``e``: an edge of the time-travel window —
    running or ended in the last ``param`` days (pattern
    ``temporal.edges_active_clause``)."""
    return f"(e.valid_to IS NULL OR e.valid_to > now() - make_interval(days => {param}))"


def _day_end(day) -> datetime:
    """Midnight after ``day`` in Berlin — never ambiguous (DST change at 2/3 am)."""
    return datetime.combine(day + timedelta(days=1), time(), tzinfo=timefmt.TZ)


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_graph_as_of(raw: str | None) -> datetime | None:
    """``?as_of=`` of the graph. A plain date (date field "Fester Stand",
    ``/graph?as_of=2026-09-22``) is the END of that Berlin day (ADR N7):
    ``_day_end(day) − 1 µs`` in UTC — the same cut as the slider stage
    of that day (review a47: parse_as_of read UTC midnight, 02:00 Berlin).
    Points in time and unreadable input as ``temporal.parse_as_of``; for 9999-12-31
    there is no following day, there it stays at its UTC midnight."""
    value = (raw or "").strip()
    if _DATE_ONLY.fullmatch(value):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return None                      # like parse_as_of: no time travel
        if day < date.max:
            return (_day_end(day) - timedelta(microseconds=1)).astimezone(timezone.utc)
    return parse_as_of(raw)


def timeline(now: datetime, *, since: datetime | None) -> dict[str, Any]:
    """``meta.timeline`` for ``/api/graph?timeline=1``: ``stages`` (each ``at`` as
    ISO in UTC and ``label``), ``first_label``/``last_label`` below the slider,
    ``marker_stage``/``marker_pos`` for "zuletzt hier" (stage of the marker day,
    position as pos-N in steps of 5; None without a marker in the window).
    ``since`` is the effective marker (pulse_data.marker_since)."""
    today = timefmt.local_day(now)
    stages = []
    for k in range(STAGES - 1):
        day = today - timedelta(days=STAGES - 1 - k)
        stages.append({"at": timefmt.iso(_day_end(day)),
                       "label": timefmt.fmt_day(day, today=today)})
    stages.append({"at": timefmt.iso(now), "label": _("now")})
    marker_stage = marker_pos = None
    if since is not None:
        back = (today - timefmt.local_day(since)).days
        if 0 <= back < STAGES:
            marker_stage = STAGES - 1 - back
            marker_pos = 5 * round(marker_stage * 100 / (STAGES - 1) / 5)
    return {"stages": stages, "first_label": stages[0]["label"], "last_label": _("today"),
            "marker_stage": marker_stage, "marker_pos": marker_pos}


async def ended_edges(conn: asyncpg.Connection) -> list[dict[str, Any]]:
    """Edges with ``valid_to`` in the last ``WINDOW_DAYS`` days (rows like
    the active edge read). Only graph_payload checks the ends against the
    visible node set — the secret guardrail lives there (never as a
    SQL predicate)."""
    return [edge_row(r) for r in await conn.fetch(_ENDED_SQL, WINDOW_DAYS)]


async def window_edges(conn: asyncpg.Connection,
                       node_ids: list[str]) -> list[dict[str, Any]]:
    """Ego mode: all edges of the window (running or ended) between
    ``node_ids`` — the nodes of the ego BFS over the same edges, secrets are
    already out there. graph_payload appends what is not already in the payload as an edge of
    "jetzt"."""
    if not node_ids:
        return []
    rows = await conn.fetch(
        f"SELECT {EDGE_COLS} FROM edges e WHERE {window_pred('$1')}"
        " AND e.src_id = ANY($2::uuid[]) AND e.dst_id = ANY($2::uuid[])",
        WINDOW_DAYS, node_ids)
    return [edge_row(r) for r in rows]


def edge_row(r: Any) -> dict[str, Any]:
    """Edge row → dict for graph_payload (ids as str, times stay datetime)."""
    return {"id": str(r["id"]), "src_id": str(r["src_id"]), "dst_id": str(r["dst_id"]),
            "label": r["label"], "created_at": r["created_at"],
            "valid_from": r["valid_from"], "valid_to": r["valid_to"]}
