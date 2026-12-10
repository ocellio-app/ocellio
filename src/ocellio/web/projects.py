"""S5-B / Pulse v3: project list (/projects, spec §5.3) and project detail page
(/projects/{id}, spec §5.4) with edge explorer.

Read-only, session-gated GET without forms (no CSRF). Builds on tested
building blocks: project_data (header, board, content), project_list (rows of the
list), project_page (stat cards, explorer, compact history), pulse_data
(the ONE event resolution per request, plan A3). The visit marker is only
read here (read_pulse_seen) — "new" means the same everywhere as in the Pulse.
"""
from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.csrf import generate_csrf_token, set_csrf_cookie
from ocellio.web import pulse_data
from ocellio.web.deps import get_pool, normalize_uuid, require_session
from ocellio.web.i18n import gettext as _
from ocellio.web.markdown_render import render_markdown
from ocellio.web.project_data import project_detail
from ocellio.web.project_page import detail_view, edges_limit, edges_mode
from ocellio.web.project_list import SORTS, list_rows
from ocellio.web.pulse_data import read_pulse_seen
from ocellio.web.templates import render

router = APIRouter(tags=["web-projekte"])


# English routes (task 06b09311, owner decision 2026-11-27: "English + redirect"): the
# old German paths answer 301 to the same place, query string included, so
# bookmarks and links in existing entries keep working.
def _moved(request: Request, path: str) -> RedirectResponse:
    q = request.url.query
    return RedirectResponse(path + (f"?{q}" if q else ""), status_code=301)


@router.get("/projekte")
async def projects_moved(request: Request) -> RedirectResponse:
    return _moved(request, "/projects")


@router.get("/projekte/{project_id}")
async def project_moved(project_id: str, request: Request) -> RedirectResponse:
    return _moved(request, f"/projects/{quote(project_id, safe='')}")


@router.get("/projekte/{project_id}/board")
async def project_board_moved(project_id: str, request: Request) -> RedirectResponse:
    return _moved(request, f"/projects/{quote(project_id, safe='')}/board")


def _not_found(request: Request):
    return render("error.html", request, status_code=404, code=404,
                  message=_("Project not found."), show_nav=True)


@router.get("/projects")
async def projects_list(request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """One row per active kind='project' node (plus "No project"), sorted by
    movement like the Pulse tiles (events in the window)."""
    auth = await require_session(request, pool)
    sort = request.query_params.get("sort", "activity")
    if sort not in SORTS:
        sort = "activity"
    async with pool.acquire() as conn:
        marker = await read_pulse_seen(conn, auth.user_id)
        # Resolved via the module (not imported): the test spy of the one
        # resolution per request (plan A3) counts this call.
        resolved = await pulse_data.resolve_events(conn)
        now = await conn.fetchval("SELECT now()")
        rows = await list_rows(conn, resolved=resolved, marker=marker, now=now, sort=sort)
    # Read-only page; the only form is the shared nav's logout → needs a CSRF token.
    token = generate_csrf_token()
    resp = render("projects.html", request, show_nav=True, csrf_token=token, rows=rows,
                  sort=sort)
    set_csrf_cookie(resp, token)
    return resp


@router.get("/projects/{project_id}")
async def project_detail_page(request: Request, project_id: str,
                              pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Detail page of a project (spec §5.4): header, four stat cards, edge
    explorer (``?kanten=alle|cross|neu|curator``, ``?n=`` rows in steps of
    50), compact history, on the right neighbourhood, board and content by
    kind. Broken/unknown UUID → 404."""
    auth = await require_session(request, pool)
    # Normalise, don't just validate (like entity_detail): urn:uuid:/braced/
    # uppercase forms parse as Python UUIDs but break the ::uuid codec (500) or
    # the pulse_feed string comparison (silently empty history). Canonicalise once.
    project_id = normalize_uuid(project_id)
    if project_id is None:
        return _not_found(request)
    q = request.query_params
    async with pool.acquire() as conn:
        d = await project_detail(conn, project_id)
        if d is None:
            return _not_found(request)
        marker = await read_pulse_seen(conn, auth.user_id)
        resolved = await pulse_data.resolve_events(conn)
        now = await conn.fetchval("SELECT now()")
        view = await detail_view(conn, d, resolved=resolved, marker=marker,
                                 is_admin=auth.scope.is_admin(),
                                 mode=edges_mode(q.get("kanten")),
                                 limit=edges_limit(q.get("n")), now=now)
    body_html = render_markdown(d["body"])
    token = generate_csrf_token()  # shared nav logout form
    resp = render("project_detail.html", request, show_nav=True, csrf_token=token,
                  d=d, body_html=body_html, **view)
    set_csrf_cookie(resp, token)
    return resp


@router.get("/projects/{project_id}/board")
async def project_board_page(request: Request, project_id: str,
                             pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """S5-G: board page of a project — the task states as real columns
    (read-only; status changes stay a matter for the agents via MCP). Same
    UUID/404 handling as the detail page."""
    await require_session(request, pool)
    project_id = normalize_uuid(project_id)
    if project_id is None:
        return _not_found(request)
    async with pool.acquire() as conn:
        d = await project_detail(conn, project_id)
    if d is None:
        return _not_found(request)
    token = generate_csrf_token()  # shared nav logout form
    resp = render("project_board.html", request, show_nav=True, csrf_token=token, d=d)
    set_csrf_cookie(resp, token)
    return resp
