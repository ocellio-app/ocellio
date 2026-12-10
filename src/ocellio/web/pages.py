"""Server-rendered read-only pages (S4 §3). Session-gated except /login."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from functools import partial
from typing import Annotated
from urllib.parse import quote, urlencode

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from markupsafe import Markup, escape

from ocellio.auth.csrf import generate_csrf_token, set_csrf_cookie
from ocellio.auth.passkeys import count_passkeys_for_user
from ocellio.auth.pending import (
    PENDING_COOKIE,
    clear_pending_cookie,
    consume_pending,
    find_active_pending,
)
from ocellio.auth.scope import is_secret_kind
from ocellio.auth.sessions import resolve_session
from ocellio.auth.signin_method import read_signin_cookie
from ocellio.temporal import parse_as_of
from ocellio.web import timefmt
from ocellio.web.actors import actor_label, user_names
from ocellio.web.attribute_text import rows as attribute_rows
from ocellio.web.connections import fetch_breadcrumb, fetch_trail, group_connections
from ocellio.web.deps import (
    get_embedder,
    get_pool,
    normalize_uuid,
    require_session,
    validate_next,
)
from ocellio.web.i18n import gettext as _
from ocellio.web.kind_palette import GRAPH_KINDS, graph_palette, kind_initial, kind_slug
from ocellio.web.markdown_render import render_markdown
from ocellio.web.security import apply_security_headers
from ocellio.web.templates import render

router = APIRouter(tags=["web"])

# ---- dashboard helpers — 1:1 ports of v1 (plexus src/ui/layout.ts + home.ts
# + src/db/repositories/activity_log.ts) -------------------------------------

def _format_date(value: datetime | None) -> str:
    """v1 formatDate (layout.ts): 'YYYY-MM-DD HH:MM' in UTC, '—' for empty."""
    if value is None:
        return "—"
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


_MARK_SPLIT_RE = re.compile(r"(<mark>|</mark>)")


def _render_title(title: str, *, highlighted: bool) -> Markup:
    """v1 renderTitle (entities.ts) — mark-only tag whitelist. When searching,
    the title may contain pre-baked <mark>…</mark> markers (ts_headline here,
    search::highlight in v1). Split on the literal markers, escape every
    fragment, and re-wrap the highlighted ones — everything except <mark>
    stays escaped (XSS boundary)."""
    if not highlighted:
        return escape(title)
    out: list[str] = []
    inside = False
    for part in _MARK_SPLIT_RE.split(title):
        if part == "<mark>":
            inside = True
            continue
        if part == "</mark>":
            inside = False
            continue
        out.append(f"<mark>{escape(part)}</mark>" if inside else str(escape(part)))
    return Markup("".join(out))


# Cluster dashboard helper -------------------------------------------------
def _relative(dt: datetime | None, now: datetime) -> str:
    """Compact relative time in the UI language ('2 min ago' / 'vor 2 Min'),
    falling back to the absolute date for anything older than ~30 days. '—'
    for never."""
    if dt is None:
        return "—"
    secs = (now - dt).total_seconds()
    if secs < 90:
        return _("just now")
    mins = secs / 60
    if mins < 60:
        return _("%(n)s min ago") % {"n": int(mins)}
    hours = mins / 60
    if hours < 24:
        return _("%(n)s h ago") % {"n": int(hours)}
    days = hours / 24
    return _("%(n)s d ago") % {"n": int(days)} if days < 30 else _format_date(dt)


@router.get("/login")
async def login_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Render the login page in one of v1's three modes (src/routes/auth.ts):
    'initial' (token form only), 'enroll' (pending-auth + no passkey yet),
    'passkey' (pending-auth + passkeys exist → confirm with passkey).
    Hints are v1-verbatim, including the German copy."""
    # Already signed in (e.g. fresh from bootstrap, or a stale /login tab):
    # the login form would only confuse — go straight to the dashboard.
    if await resolve_session(request, pool):
        return apply_security_headers(RedirectResponse("/dashboard", status_code=302))
    next_path = validate_next(request.query_params.get("next"))
    token = generate_csrf_token()
    mode, hint, error, drop_pending = "initial", None, None, False
    pending_cookie = request.cookies.get(PENDING_COOKIE, "")
    if pending_cookie:
        async with pool.acquire() as conn:
            pending = await find_active_pending(conn, pending_cookie)
            if pending is not None and not pending["is_active"]:
                # v1: clear pending and surface the only non-uniform error.
                await consume_pending(conn, pending_cookie)
                error, drop_pending = _("This user is no longer active."), True
            elif pending is not None:
                if await count_passkeys_for_user(conn, pending["user_id"]) == 0:
                    mode, hint = "enroll", _("Passkey for %(name)s") % {"name": pending["name"]}
                else:
                    mode, hint = "passkey", _("Signed in as %(name)s") % {"name": pending["name"]}
    # Task 06b18320: the account's sign-in method, remembered by this browser.
    signin = None if request.query_params.get("method") == "token" else read_signin_cookie(request)
    resp = render("login.html", request, show_nav=False, next=next_path,
                  csrf_token=token, mode=mode, hint=hint, error=error, signin=signin)
    set_csrf_cookie(resp, token)
    if drop_pending:
        clear_pending_cookie(resp)
    return resp


@router.get("/")
async def index(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    await require_session(request, pool)  # gate; RedirectToLogin handled globally
    return RedirectResponse("/pulse", status_code=302)


@router.get("/dashboard")
async def dashboard(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """S5-A: /dashboard has moved to the Pulse. Old bookmarks/redirects land
    softly on /pulse (the project view now lives under /projects)."""
    await require_session(request, pool)  # gate; RedirectToLogin handled globally
    return RedirectResponse("/pulse", status_code=302)


# ---- Knowledge page (S5-C task 3, Knowledge v3 a45): one search, facets, landing
# --------------------------------------------------------------------------
# Sentinel: "take this param over unchanged" (vs. empty string = remove)
# — the same pattern as pulse._pulse_query.
_KEEP = object()


def _knowledge_query(*, q=_KEEP, kind=_KEEP, kontext=_KEEP, projekt=_KEEP, seit=_KEEP,
                  sort=_KEEP, seite=_KEEP, f_q=None, f_kind=None, f_kontext=None,
                  f_projekt=None, f_seit=None, f_sort=None) -> str:
    """Builds ``/entities?…`` and PRESERVES the other active filters in doing so
    (combinability). A param that is not passed keeps its active value
    (``_KEEP``); an empty string removes it. `seite` is deliberately NOT
    bound: every filter change (chip/facet/token/sort) drops it →
    page 1; only the pagination passes `seite` through explicitly. Fixed order
    q→kind→kontext→projekt→seit→sort→seite for stable, testable URLs. No JS
    needed (href-helper pattern v2.1)."""
    def pick(value, active):
        return active if value is _KEEP else value
    params = [(k, v) for k, v in (
        ("q", pick(q, f_q)), ("kind", pick(kind, f_kind)),
        ("kontext", pick(kontext, f_kontext)), ("projekt", pick(projekt, f_projekt)),
        ("seit", pick(seit, f_seit)), ("sort", pick(sort, f_sort)),
        ("seite", None if seite is _KEEP else seite)) if v]
    return "/entities" + ("?" + urlencode(params) if params else "")


def _knowledge_row(hit: dict, *, rel: str, is_new: bool) -> dict:
    """One hit row of the knowledge_data shape → template row. The XSS boundary
    lies in _render_title: `snippet_html` carries ts_headline markers over the
    RAW title (unescaped source text!) — _render_title splits at the literal
    <mark> markers, escapes every fragment and wraps only the hits anew.
    Without q, snippet_html is None → plain escape(title). ``rel`` is the
    time label (timefmt), ``is_new`` the new dot (created after the marker)."""
    snippet = hit["snippet_html"]
    return {
        **{k: hit[k] for k in ("id", "title", "kind", "context", "pj_idx", "project_id",
                               "project_title", "rel_w", "edge_n", "excerpt", "version",
                               "who")},
        "title_html": _render_title(snippet or hit["title"],
                                    highlighted=bool(snippet)),
        "kind_slug": kind_slug(hit["kind"]),
        "kind_initial": kind_initial(hit["kind"]),
        "updated_rel": rel, "is_new": is_new,
    }


@router.get("/entities")
async def entities_list(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    embedder=Depends(get_embedder),
):
    """Knowledge page (spec Pulse v3 §5.2). Route stays ``/entities``
    (bookmarks/links), query params ``q``/``kind``/``kontext``/``projekt``/
    ``seit=besuch``/``sort=datum``/``seite`` (1-indexed externally). Data and
    view are provided by web.knowledge_view (filters, landing view, facets, tokens) and
    web.knowledge_data (``search_knowledge``: search and browse mode, facets within the
    hits, ``?projekt=`` before pagination, RRF relevance). The Pulse marker
    is only read (plan B1).

    XSS: the title highlights are re-escaped via _render_title (marker-only
    whitelist) — snippet_html is never output raw with |safe."""
    from ocellio.web import knowledge_view as wv  # cycle-safe (lazy): → pulse_data → pages

    auth = await require_session(request, pool)
    data = await wv.load(pool, embedder, wv.parse_filters(request.query_params),
                         user_id=auth.user_id)
    f = data["f"]
    # href helper bound to the active filters — every link carries the OTHER
    # active params (combinability); a filter change resets the page
    # (seite unbound).
    href = partial(_knowledge_query, f_q=f.q or None, f_kind=f.kind, f_kontext=f.kontext,
                   f_projekt=f.projekt, f_seit=f.seit, f_sort=f.sort)
    hits = [_knowledge_row(h, rel=wv.rel(h["updated_at"], data["now"]),
                        # in "New since" every row is new — no dot there
                        is_new=not f.seit and h["created_at"] > data["start"])
            for h in (data["result"]["hits"] if data["result"] else [])]
    token = generate_csrf_token()
    resp = render("knowledge.html", request, show_nav=True, csrf_token=token,
                  hits=hits, **wv.context(data, href))
    set_csrf_cookie(resp, token)
    return resp


@router.get("/entities/{node_id}")
async def entity_detail(request: Request, node_id: str,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Entity page (Pulse v3 §5.5, a44). The building blocks live in
    web.entity_data; what stays here is 404, secret gate, project redirect and the
    peek partial. ``?verb=alle|cross|in`` filters the connections BEFORE
    grouping, counter and meta line always count all visible ones —
    provenance included (acceptance a44, q3)."""
    from ocellio.web import entity_data as ed  # cycle-safe (lazy): → pulse_data → pages

    auth = await require_session(request, pool)
    # Normalise, don't just validate: urn:/braced/uppercase forms parse as
    # Python UUIDs but break the ::uuid codec and row-id string comparison.
    node_id = normalize_uuid(node_id)
    if node_id is None:
        return render("error.html", request, status_code=404,
                      code=404, message=_("Entity not found"), show_nav=True)
    # Time travel (UX wave C): ?as_of= filters every edge read through the
    # shared temporal clause. Node fields stay current (phase 1: edges only).
    as_of = parse_as_of(request.query_params.get("as_of"))
    verb = ed.parse_verb(request.query_params.get("verb"))
    async with pool.acquire() as conn:
        node = await conn.fetchrow(
            "SELECT id, kind, title, body, properties, context, status, version, "
            "created_at, updated_at, updated_by FROM nodes WHERE id = $1::uuid", node_id)
        secret = node is not None and is_secret_kind(node["kind"])
        if node is None or (secret and not auth.scope.is_admin()):
            # Non-admin: leak-free 404 for secrets (matches MCP get_entity).
            return render("error.html", request, status_code=404,
                          code=404, message=_("Entity not found"), show_nav=True)

        # S5-B task 4: active project nodes route to the dedicated project page —
        # but ONLY for a plain full-page view. Redirect must not fire for:
        #   ?raw=1     — explicit opt-out ("view as entity").
        #   ?partial=1 — Peek slide-over fetches the fragment; a 302 the fetch
        #                follows would trip the full-page guard → navigation away
        #                (regression vs a18).
        #   ?as_of=    — time travel would bounce to /projects and lose the as_of.
        q = request.query_params
        if (node["kind"] == "project" and node["status"] == "active"
                and q.get("raw") != "1" and q.get("partial") != "1"
                and not q.get("as_of")):
            return RedirectResponse(f"/projects/{node_id}", status_code=302)

        edges = await ed.load_edges(conn, node_id, as_of)
        history_rows = await ed.load_history(conn, node_id)
        membership = await ed.load_membership(conn, node_id, edges)
        now = await conn.fetchval("SELECT now()")
        is_new = await ed.is_new_for(conn, auth.user_id, node["created_at"], now)
        # Resolve actors as in the Pulse: the raw user UUID blew up the history
        # row on mobile (390 px, ADR addendum 06abbdf3 point 6).
        names = (await user_names(conn)
                 if history_rows or node["updated_by"] or any(e["created_by"] for e in edges)
                 else {})
        # cross/who/when before the trail: its direct peers carry the badge too.
        ed.annotate_edges(edges, node_id, membership=membership, names=names, now=now)
        breadcrumb = await fetch_breadcrumb(conn, node_id, as_of)
        trail = await fetch_trail(conn, node_id, edges, as_of)

    if secret:
        body = _("[redacted — secret kind; readable only via MCP get_entity by an admin token]")
        properties, has_attributes, attr_rows = "{}", False, []
    else:
        body = node["body"] or ""
        props = node["properties"]
        props = props if isinstance(props, (dict, list)) else json.loads(props or "{}")
        has_attributes = bool(props)
        # Full page renders structured dt/dd rows (attribute_text); the peek
        # partial keeps the raw JSON dump (untouched Desktop-Extra).
        properties = json.dumps(props, indent=2, ensure_ascii=False)
        attr_rows = attribute_rows(props if isinstance(props, dict) else {})

    everything = group_connections(edges)
    shown = group_connections(ed.filter_edges(edges, verb))
    asof_qs = f"?as_of={quote(as_of.isoformat())}" if as_of else ""
    ctx = dict(entity={"id": str(node["id"]), "kind": node["kind"],
                       "kind_slug": kind_slug(node["kind"]),
                       "kind_initial": kind_initial(node["kind"]),
                       "title": node["title"], "context": node["context"],
                       "status": node["status"], "version": node["version"]},
               updated_label=timefmt.fmt_ago(node["updated_at"], now=now),
               updated_by=(actor_label(node["updated_by"], names)
                           if node["updated_by"] else None),
               project=ed.project_of(node_id, membership), is_new=is_new,
               body=body, body_html=render_markdown(body), properties=properties,
               attr_rows=attr_rows, has_attributes=has_attributes, is_secret=secret,
               breadcrumb=breadcrumb, origin_line=ed.origin_line(edges), trail=trail,
               history=ed.history_rows(history_rows, node_id=node_id,
                                       version=node["version"], names=names, now=now),
               as_of_label=ed.as_of_label(request.query_params.get("as_of"), as_of, now),
               as_of_date=timefmt.local_day(as_of).isoformat() if as_of else "",
               asof_qs=asof_qs, verb=verb,
               verb_pills=[{"key": k, "label": _(label), "href": ed.verb_href(k, as_of)}
                           for k, label in ed.VERB_FILTERS],
               verb_empty=_(ed.VERB_EMPTY[verb]), verb_reset=ed.verb_href("alle", as_of),
               connection_count=everything["connection_count"],
               provenance_total=everything["provenance_count"],
               # The ego (/api/graph) shows only active nodes around an active
               # focus: without one of them no empty map next to "n connections"
               # (review a44: archived predecessor via supersedes).
               has_neighbours=node["status"] == "active" and any(
                   e["peer_status"] == "active" and e["peer_id"] != node_id for e in edges),
               cross_count=group_connections(
                   ed.filter_edges(edges, "cross"))["connection_count"],
               groups=shown["groups"], backlink_groups=shown["backlink_groups"],
               backlink_count=shown["backlink_count"],
               provenance_groups=shown["provenance_groups"],
               provenance_count=shown["provenance_count"])

    # Peek slide-over (UX wave D): ?partial=1 renders the article innards
    # without the base chrome — server-rendered and -escaped, no scripts.
    if request.query_params.get("partial") == "1":
        return render("entity_detail_partial.html", request, show_nav=False, **ctx)

    token = generate_csrf_token()
    # Spec §4.1: no main tab is active on the entity page.
    resp = render("entity_detail.html", request, show_nav=True, csrf_token=token,
                  active_nav="none", **ctx)
    set_csrf_cookie(resp, token)
    return resp


@router.get("/graph")
async def graph_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """v1 parity: plexus src/ui/pages/graph.ts (renderGraphPage + GRAPH_SCRIPT).

    The page itself is static — D3 fetches /api/graph (web/api.py), which maps
    v1's SurrealDB entities/edges onto ocellio's Postgres nodes/edges with the
    same visible semantics (graph_payload.py ports graph_payload.ts verbatim;
    secret-kind nodes are filter_secrets()-excluded before the payload is
    built, so their titles never reach the page and their edges show up as
    dropped/cut). v1's inline <script>/style= are the external graph-*.js
    modules and graph.css (strict CSP); d3 is vendored under /assets/<v>/.
    """
    await require_session(request, pool)
    token = generate_csrf_token()
    # v1 kindColors (graph.ts renderGraphPage): legend swatches and node palette
    # are two halves of one palette — both from kind_palette (a46, F064).
    resp = render("graph.html", request, show_nav=True, csrf_token=token,
                  graph_kinds=GRAPH_KINDS, graph_palette=graph_palette())
    set_csrf_cookie(resp, token)
    return resp


@router.get("/help")
async def help_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    await require_session(request, pool)
    token = generate_csrf_token()
    resp = render("help.html", request, show_nav=True, csrf_token=token)
    set_csrf_cookie(resp, token)
    return resp
