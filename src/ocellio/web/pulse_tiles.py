"""Project tiles of the Pulse v3 (plan B4, spec §5.1 no. 3). Read-only.

Tiles show only projects with movement in the 14-day window, in the
order of the facets (events desc), at most ``MAX_TILES``; the rest
appears as "+n more → Projects" below (ADR N2; "more" instead of "quiet"
since acceptance a43, question 7 — projects with movement beyond
the eight tiles count too). Everything derives from the
ONE event resolution of the request (plan A3): sparkline =
``activity_band(filter_events(events, project_id=…))`` with a shared scale
across all tiles, badge = visible feed rows since the marker
(``new_since.per_project``), "what last" = newest feed group.

Deliberately without ``project_rows``: its ``project_clusters`` reads all nodes
and edges for numbers and member lists — the tile needs none of that.
Tasks and GitHub badge come from the same building blocks as the project list.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from ocellio.integrations import github_app
from ocellio.web.i18n import gettext as _
from ocellio.web.edge_rows import when_short
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.project_data import (
    _SEG_ORDER,
    _STATE_SHORT,
    _badge,
    _project_repos,
    _task_counts,
    _task_segbar,
)
from ocellio.web.pulse_data import (
    BAND_DAYS,
    activity_band,
    condense,
    filter_events,
    group_verb,
    marker_since,
    pct_step,
)

MAX_TILES = 8
# The last two days of the sparkline use the accent colour (spec §4.3).
_RECENT_FROM = BAND_DAYS - 2


def last_parts(group: Mapping[str, Any], now: datetime) -> tuple[str, str]:
    """The tile's "what last" as (text, time): "{actor} {verb}" and the
    "when" via ``when_short`` (today relative, "yesterday", otherwise DD.MM.).
    Separate, so the tile truncates the text, never the time (like the list)."""
    return f"{group['actor_label']} {group_verb(group)}", when_short(group["latest_at"], now)


def last_short(group: Mapping[str, Any], now: datetime) -> str:
    """"What last" in one piece: "{actor} {verb} · {when}" (title)."""
    what, rel = last_parts(group, now)
    return f"{what} · {rel}"


def _last_fields(groups: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, str]:
    if not groups:
        return {"last_short": "", "last_what": "", "last_rel": ""}
    what, rel = last_parts(groups[0], now)
    return {"last_short": f"{what} · {rel}", "last_what": what, "last_rel": rel}


def task_short(counts: Mapping[str, int]) -> str:
    """Short line of the tile: the first two occupied states, otherwise "no tasks"."""
    parts = [f"{counts[s]} {_(_STATE_SHORT[s])}" for s in _SEG_ORDER if counts.get(s)]
    return " · ".join(parts[:2]) if parts else _("no tasks")


def links_by_project(cross_edges: Sequence[Mapping[str, Any]],
                     proj_of: ProjectMembership) -> dict[str, set[str]]:
    """Project → other projects with at least one active cross edge
    (tile tag "⇄ n projects"). A project counts for each end whose project
    set it belongs to (sub-project one level towards the parent project, ADR
    N5); the counterpart counts with its display project."""
    links: dict[str, set[str]] = {}
    for e in cross_edges:
        for here, there in ((e["src"], e["dst"]), (e["dst"], e["src"])):
            if there["project_id"] is None:
                continue
            for pid in proj_of.projects_of(here["id"]):
                links.setdefault(pid, set()).add(there["project_id"])
    return links


def day_counts(events: Sequence[Mapping[str, Any]], now: datetime) -> list[int]:
    """Events per Berlin calendar day of the last 14 days, oldest first
    (tiles and project list)."""
    return [d["total"] for d in activity_band(list(events), now=now)]


def spark_bars(counts: Sequence[int], scale: int) -> list[dict[str, Any]]:
    """Sparkline bars ``{h_class, recent}`` on the shared scale ``scale``.
    ``recent`` (accent colour) only for the last two days WITH activity: an
    empty day stays quiet — two purple 2 px stubs read on quiet
    projects like "something is happening right now" (review RC)."""
    return [{"h_class": f"h-{pct_step(v, scale)}", "recent": i >= _RECENT_FROM and v > 0}
            for i, v in enumerate(counts)]


def _new_rows(events: Sequence[Mapping[str, Any]], since: datetime | None) -> int:
    """Visible feed rows after ``since`` (None: whole window) — the same
    count as ``new_since.per_project``, here for "No project"."""
    return sum(1 for g in condense(list(events))
               if since is None or g["latest_at"] > since)


def build_tiles(projects: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]],
                *, orphan_count: int, per_project: Mapping[str, int],
                links: Mapping[str, set[str]], since: datetime | None, now: datetime,
                selected: str | None, task_counts: Mapping[str, Mapping[str, int]],
                badges: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """Render-ready tiles. ``projects`` = ``feed_facets()["projects"]``
    (count desc), ``since`` = marker (capped to 14 days), ``selected``
    = chosen project id or ``"ohne"``. Returns ``{tiles, orphan,
    quiet_n}``; ``orphan`` is None without events without a project."""
    eff = marker_since(since, now)
    moving = [p for p in projects if p["count"] > 0][:MAX_TILES]
    per_pid = {p["id"]: filter_events(list(events), project_id=p["id"]) for p in moving}
    orphan_events = filter_events(list(events), project_id="ohne") if orphan_count else []
    series = {pid: day_counts(evs, now) for pid, evs in per_pid.items()}
    orphan_series = day_counts(orphan_events, now) if orphan_count else []
    scale = max([v for s in series.values() for v in s] + orphan_series + [0])
    tiles = []
    for p in moving:
        pid = p["id"]
        groups = condense(per_pid[pid])
        counts = task_counts.get(pid) or {}
        badge = badges.get(pid)
        tiles.append({
            "id": pid, "title": p["title"], "pj_idx": p["pj_idx"],
            "is_sel": pid == selected, "new_n": per_project.get(pid, 0),
            "spark": spark_bars(series[pid], scale),
            **_last_fields(groups, now),
            "task_segbar": _task_segbar(dict(counts)) if counts else [],
            "task_short": task_short(counts),
            "gh_text": badge["text"] if badge else _("no repo"),
            "links_n": len(links.get(pid, ())),
        })
    orphan = None
    if orphan_count:
        groups = condense(orphan_events)
        orphan = {"is_sel": selected == "ohne", "new_n": _new_rows(orphan_events, eff),
                  "spark": spark_bars(orphan_series, scale),
                  **_last_fields(groups, now)}
    return {"tiles": tiles, "orphan": orphan, "quiet_n": len(projects) - len(tiles)}


async def pulse_tiles(conn: asyncpg.Connection, *, events: Sequence[Mapping[str, Any]],
                      facets: Mapping[str, Any], per_project: Mapping[str, int],
                      links: Mapping[str, set[str]], since: datetime | None,
                      now: datetime, selected: str | None) -> dict[str, Any]:
    """``build_tiles`` plus tasks and GitHub badges of the shown projects."""
    shown = [p["id"] for p in facets["projects"] if p["count"] > 0][:MAX_TILES]
    task_counts = await _task_counts(conn)
    badges: dict[str, dict[str, Any] | None] = {}
    if shown:
        status = await github_app.project_connection_status(conn)
        repos = await _project_repos(conn)
        app = await github_app.get_app(conn)
        for pid in shown:
            badges[pid] = await _badge(conn, status.get(pid, "no_repo"), project_id=pid,
                                       repo=repos.get(pid), app=app, now=now)
    return build_tiles(facets["projects"], events, orphan_count=facets["orphan_count"],
                       per_project=per_project, links=links, since=since, now=now,
                       selected=selected, task_counts=task_counts, badges=badges)
