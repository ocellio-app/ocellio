"""Project list v3 (spec 2026-09-29 §5.3, plan B4): the rows of /projects.
Read-only.

Builds on ``project_rows`` (counts, freshness, context, tasks, GitHub badge,
"what last") and adds what the list shares with the Pulse tiles — all
from the ONE event resolution of the request (plan A3):

- Order "by movement" like the tiles: events in the 14-day window
  descending, then title (``feed_facets``); quiet projects after that by
  last movement; the "No project" row last.
- Sparkline ``activity_band(filter_events(…))`` with a shared scale across all
  rows (spec §4.3), "+n new" = visible feed rows since the marker
  (``new_since.per_project``, ADR addendum 06abbdf3 no. 4), "⇄ n projects" from
  the active cross edges (``cross_project_edges``, ADR N5).
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import asyncpg

from ocellio.web.edge_data import cross_project_edges
from ocellio.web.new_since import new_since
from ocellio.web.project_data import project_rows
from ocellio.web.pulse_tiles import day_counts, links_by_project, spark_bars
from ocellio.web.pulse_data import (
    ResolvedEvents, feed_facets, filter_events, project_color_idx,
)


# Sort orders of /projects (owner 2026-12-08: "die sortierung muss dann
# einstellbar sein, neustes, ältestes etc."). "activity" is the order of the
# Pulse tiles; newest/oldest go by the project's creation time.
SORTS = ("activity", "newest", "oldest", "name")


def order_rows(rows: list[dict[str, Any]],
               facets_projects: list[Mapping[str, Any]],
               sort: str = "activity") -> list[dict[str, Any]]:
    """Order of the Pulse tiles (events in the window desc, then title) for
    projects with movement; quiet ones after that by last movement (``last_change``
    desc, without last) like the v2 list — their window count 0 would otherwise sort
    by title only. The "No project" row (id None) last."""
    if sort in ("newest", "oldest", "name"):
        def by(r: Mapping[str, Any]) -> tuple:
            created = r.get("created_at")
            if sort == "name":
                return (r["id"] is None, (r.get("name") or "").casefold())
            stamp = created.timestamp() if created else 0.0
            return (r["id"] is None, created is None, -stamp if sort == "newest" else stamp)
        return sorted(rows, key=by)
    rank = {p["id"]: i for i, p in enumerate(facets_projects) if p.get("count")}

    def key(r: Mapping[str, Any]) -> tuple[bool, int, bool, float]:
        last = r.get("last_change")
        return (r["id"] is None, rank.get(r["id"], len(rank)), last is None,
                -last.timestamp() if last else 0.0)
    return sorted(rows, key=key)


async def list_rows(conn: asyncpg.Connection, *, resolved: ResolvedEvents,
                    marker: datetime | None, now: datetime,
                    sort: str = "activity") -> list[dict[str, Any]]:
    """Render-ready rows of the project list. ``marker``: the visit marker
    (read only, ``read_pulse_seen``)."""
    events, projects = resolved
    rows = await project_rows(conn, resolved=resolved)
    facets = await feed_facets(conn, now=now, resolved=resolved)
    cross = (await cross_project_edges(conn, limit=None, proj_of=resolved.proj_of, now=now)
             if resolved.proj_of else [])
    links = links_by_project(cross, resolved.proj_of) if resolved.proj_of else {}
    news = new_since(events, since=marker, now=now, cross_edges=cross, projects=projects)
    series = {r["id"]: day_counts(filter_events(list(events), project_id=r["id"]), now)
              for r in rows if r["id"] is not None}
    scale = max([v for s in series.values() for v in s] + [0])
    for r in rows:
        pid = r["id"]
        r["pj_idx"] = project_color_idx(pid) if pid else None
        r["new_n"] = news["per_project"].get(pid, 0) if pid else 0
        r["links_n"] = len(links.get(pid, ())) if pid else 0
        r["spark"] = spark_bars(series[pid], scale) if pid else []
    return order_rows(rows, facets["projects"], sort)
