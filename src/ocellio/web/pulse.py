"""Puls v3 (spec 2026-09-29 §5.1): start screen — new-since-you counter,
project tiles by movement, history of ONE project with expanders, on the right
decisions (admin), "Between projects" and stats. Read-only; the only
write action is the visit marker (touch_pulse_seen, only here).

One event resolution per request (plan A3): counter, tiles, feed and
facets derive from the same ``resolve_events`` pass; the
cross edges get its project assignment passed through.
"""
from __future__ import annotations

from functools import partial
from typing import Annotated
from urllib.parse import urlencode

import asyncpg
from fastapi import APIRouter, Depends, Request

from ocellio.auth.csrf import generate_csrf_token, set_csrf_cookie
from ocellio.curator import proposals as curator_proposals
from ocellio.web import timefmt
from ocellio.web.deps import get_pool, normalize_uuid, require_session
from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _
from ocellio.web.edge_data import cross_project_edges
from ocellio.web.new_since import new_since
from ocellio.web.pulse_feed_view import feed_view
from ocellio.web.pulse_side import (
    PROPOSAL_SCAN,
    between_rows,
    counters,
    cross_top,
    int_text,
    decisions,
)
from ocellio.web.pulse_tiles import links_by_project, pulse_tiles
from ocellio.web.pulse_data import (
    GROUP_VERB,
    condense,
    curator_status,
    feed_facets,
    filter_events,
    graph_stats,
    marker_since,
    resolve_events,
    touch_pulse_seen,
    window_start,
)
from ocellio.web.templates import render

router = APIRouter(tags=["web-pulse"])

# Type filter (dropdown "Type", spec §5.1 no. 1): label → ?typ=<group>, labels
# translated on use (task 06b09311). Fixed order. "Pushes" = GitHub push rows.
TYPE_CHIPS: list[tuple[str, str]] = [
    ("created", N_("Created")), ("updated", N_("Updated")), ("linked", N_("Linked")),
    ("merged", N_("Merges")), ("reverted", N_("Undone")), ("archived", N_("Archived")),
    ("pushed", N_("Pushes")),
]

# Sentinel: "take this param over unchanged" (vs. empty string = remove).
_KEEP = object()


def _pulse_query(*, projekt=_KEEP, akteur=_KEEP, typ=_KEEP, alle=_KEEP,
                 f_project: str | None = None, f_actor: str | None = None,
                 f_type: str | None = None, f_alle: bool = False) -> str:
    """Builds ``/pulse?…`` and KEEPS the other active filters
    (tile links keep akteur/typ, spec §5.1 no. 3) — also ``alle``: whoever
    loaded the last 14 days does not lose them on the next filter
    (review a41). A param that is not passed keeps its active value
    (``_KEEP``); an empty string or ``alle=False`` removes it. Fixed
    order projekt→akteur→typ→alle for stable URLs."""
    p = f_project if projekt is _KEEP else projekt
    a = f_actor if akteur is _KEEP else akteur
    t = f_type if typ is _KEEP else typ
    params = [(k, v) for k, v in (("projekt", p), ("akteur", a), ("typ", t)) if v]
    if f_alle if alle is _KEEP else alle:
        params.append(("alle", "1"))
    return "/pulse" + ("?" + urlencode(params) if params else "")


def _pick_project(raw: str | None, facets: dict) -> str | None:
    """Selected project: ``ohne`` or an active project; otherwise (also with an
    unknown UUID) the one with the most movement (ADR G2: no "All" view),
    with no project movement at all "ohne" if there are events without a project."""
    if raw == "ohne":
        return "ohne"
    pid = normalize_uuid(raw) if raw else None
    if pid and any(p["id"] == pid for p in facets["projects"]):
        return pid
    moving = [p["id"] for p in facets["projects"] if p["count"] > 0]
    if moving:
        return moving[0]
    return "ohne" if facets["orphan_count"] else None


@router.get("/pulse")
async def pulse_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    q = request.query_params
    f_actor = q.get("akteur") or None
    f_type = q.get("typ") if q.get("typ") in GROUP_VERB else None
    show_all = q.get("alle") == "1"
    is_admin = auth.scope.is_admin()
    pending = (await curator_proposals.list_proposals(
        pool, status="pending", context=None, limit=PROPOSAL_SCAN, offset=0)
        if is_admin else [])
    async with pool.acquire() as conn:
        # Advance the marker FIRST (Puls v3 B1): touch returns the state of the
        # previous visit (prev) before anything is counted.
        marker = await touch_pulse_seen(conn, auth.user_id)
        resolved = await resolve_events(conn)
        events, projects = resolved
        now = await conn.fetchval("SELECT now()")
        facets = await feed_facets(conn, now=now, resolved=resolved)
        cross = await cross_project_edges(conn, limit=None, proj_of=resolved.proj_of,
                                          now=now)
        news = new_since(events, since=marker, now=now, cross_edges=cross,
                         projects=projects)
        f_project = _pick_project(q.get("projekt"), facets)
        tiles = await pulse_tiles(
            conn, events=events, facets=facets, per_project=news["per_project"],
            links=links_by_project(cross, resolved.proj_of) if resolved.proj_of else {},
            since=marker, now=now, selected=f_project)
        groups = (condense(filter_events(events, project_id=f_project, actor=f_actor,
                                         type_group=f_type)) if f_project else [])
        feed = await feed_view(conn, groups, since=marker, now=now, show_all=show_all,
                               type_filtered=f_type is not None)
        side = await decisions(conn, pending) if is_admin else None
        stats = await graph_stats(conn)
        curator = await curator_status(conn)

    start = window_start(marker, now)
    eff = marker_since(marker, now)
    if f_project == "ohne":
        sel = {"id": "ohne", "title": _("No project"), "pj_idx": None}
    else:
        sel = next(({"id": p["id"], "title": p["title"], "pj_idx": p["pj_idx"]}
                    for p in facets["projects"] if p["id"] == f_project), None)
    href = partial(_pulse_query, f_project=f_project, f_actor=f_actor, f_type=f_type,
                   f_alle=show_all)
    actor_label = next((a["label"] for a in facets["actors"] if a["value"] == f_actor),
                       f_actor)
    token = generate_csrf_token()
    resp = render(
        "pulse.html", request, show_nav=True, csrf_token=token,
        marker_label=timefmt.fmt_when(eff, now=now) if eff else None,
        counters=counters(news, proposals=side["counts"] if side else None,
                          cross_top=(cross_top(cross, start=start, proj_of=resolved.proj_of)
                                     if resolved.proj_of else None)),
        tiles=tiles, sel=sel, feed=feed, show_all=show_all,
        between=between_rows(cross, start=start), decisions=side,
        stats=stats, curator=curator, truncated=facets["truncated"], int_text=int_text,
        facets=facets, type_chips=[(k, _(v)) for k, v in TYPE_CHIPS],
        f_actor=f_actor, f_type=f_type, actor_label=actor_label,
        type_label=_(dict(TYPE_CHIPS)[f_type]) if f_type else None,
        any_activity=bool(events), href=href)
    set_csrf_cookie(resp, token)
    return resp
