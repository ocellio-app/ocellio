"""Session-gated JSON endpoints: /api/graph (D3) + /api/search (⌘K palette)."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.auth.scope import filter_secrets, is_secret_kind
from ocellio.client_ip import real_client_ip
from ocellio.settings import settings
from ocellio.temporal import edges_active_clause
from ocellio.retrieval.search import search
from ocellio.web.deps import get_embedder, get_pool, normalize_uuid, require_session
from ocellio.web import timefmt
from ocellio.web.graph_moved import moved
from ocellio.web.graph_payload import (
    add_edge_fields, add_focus_cross, add_pulse_fields, append_nodes, build_graph_payload,
)
from ocellio.web.graph_timeline import (
    EDGE_COLS, WINDOW_DAYS, edge_row, ended_edges, parse_graph_as_of, window_edges,
    window_pred,
)
from ocellio.web.graph_timeline import timeline as timeline_meta
from ocellio.web.markdown_render import strip_markdown
from ocellio.web.ego_membership import ego_membership
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import _project_index, marker_since, read_pulse_seen
from ocellio.web.security import apply_security_headers

router = APIRouter(tags=["web-api"])

# S5-C task 4 (⌘K hookup): /api/search gets `total`/`total_capped` for
# the "Show all N results →" footer in cmdk.js. Chosen: minimally
# invasive (retrieval limit=200 + Python slice to `limit`), NOT reusing
# knowledge_data.search_knowledge() — its row shape carries
# snippet_html with <mark> highlights + project_id/pj_idx; cmdk.js renders
# snippets via textContent (CSP/XSS-clean), so a format change would
# show <mark> literally and touch both cmdk.js and the
# existing api_search tests. The same 200 fuse cap as
# knowledge_data._SEARCH_LIMIT keeps the search semantics identical
# anyway ("200+" when capped).
_SEARCH_TOTAL_LIMIT = 200

# a48 (task 06aca122, D07): one budget per signed-in user — every request runs
# a hybrid search with an embedding. One rate_limit_hit per user and window.
_SEARCH_LIMIT = InProcessRateLimiter(settings.search_rate_limit,
                                     settings.search_rate_window)
_SEARCH_REPORT = ReportThrottle(settings.search_rate_window)


def _time_meta(payload: dict, *, as_of: datetime | None, timeline: bool,
               since: datetime | None, now: datetime) -> None:
    """meta.as_of (ISO, v1), as_of_label (timefmt, the Stand pill) and
    timeline (the 14 slider stages, only with ?timeline=1)."""
    meta = payload["meta"]
    meta["as_of"] = as_of.isoformat() if as_of else None
    meta["as_of_label"] = _as_of_label(as_of, now=now) if as_of else None
    meta["timeline"] = timeline_meta(now, since=since) if timeline else None


def _as_of_label(as_of: datetime, *, now: datetime) -> str | None:
    """Stand label via timefmt; None at the far end of the datetime range —
    parse_as_of and Postgres accept 9999-12-31T23:59:59Z, its Berlin wall
    clock (+1 h) does not exist (review a47: was a 500). The client then
    shows the ISO date."""
    try:
        return timefmt.fmt_datetime(as_of, now=now)
    except OverflowError:
        return None


def _ego_node(r) -> dict:
    return {"id": str(r["id"]), "kind": r["kind"], "title": r["title"],
            "context": r["context"], "created_at": r["created_at"],
            "updated_at": r["updated_at"]}


async def _ego_bfs(conn, focus_row, depth: int, context: str | None, cap: int,
                   edge_pred: str, pred_arg) -> tuple[list[dict], bool]:
    """Hop-by-hop BFS from focus_row over the edges matching `edge_pred` (an
    SQL predicate over alias e whose one parameter is $2, bound to
    `pred_arg`). Secret-kind nodes are never traversed THROUGH; the node cap
    bounds hub explosions, newest-first ordering makes truncation
    deterministic (matching the global path)."""
    ctx_args = [context] if context else []
    visible = [_ego_node(focus_row)]
    seen = {visible[0]["id"]}
    frontier = [visible[0]["id"]]
    truncated = False
    for _ in range(depth):
        if not frontier or truncated:
            break
        n_ctx_clause = " AND n.context = $3" if context else ""
        rows = await conn.fetch(
            f"""SELECT DISTINCT n.id, n.kind, n.title, n.context, n.created_at,
                                n.updated_at
                 FROM edges e
                 JOIN nodes n ON n.id = CASE WHEN e.src_id = ANY($1::uuid[])
                                             THEN e.dst_id ELSE e.src_id END
                WHERE {edge_pred}
                  AND (e.src_id = ANY($1::uuid[]) OR e.dst_id = ANY($1::uuid[]))
                  AND n.status = 'active'""" + n_ctx_clause
            + " ORDER BY n.updated_at DESC",
            frontier, pred_arg, *ctx_args)
        frontier = []
        for r in rows:
            nid = str(r["id"])
            if nid in seen or is_secret_kind(r["kind"]):
                continue
            if len(visible) >= cap:
                truncated = True
                break
            seen.add(nid)
            visible.append(_ego_node(r))
            frontier.append(nid)
    return visible, truncated


async def _ego_subgraph(conn, focus: str, depth: int, context: str | None,
                        cap: int, as_of=None, *, window: bool = False,
                        ) -> tuple[list[dict], list[dict], bool, list[dict], list[dict]]:
    """Induced k-hop subgraph around focus (UX wave B). BFS hop by hop in
    Python so secret-kind nodes are never traversed THROUGH — anything
    reachable only via a secret stays invisible, and is_secret_kind's
    canonicalisation has no SQL equivalent (same posture as the entity-page
    breadcrumb). Returns ([], [], False, [], []) for a missing, archived, or
    secret focus — leak-free by construction. Ego dropped_edges is
    structurally 0: secrets are excluded during the BFS, so the induced-edge
    query only sees visible endpoints.

    `window` (?timeline=1 without as_of, review a47): a second BFS runs over
    the edges of the time-travel window (running or ended in the last 14
    days), so a stage shows what as_of at that moment shows — a former
    neighbour, reachable only over an edge that ended in the window, too.
    Its nodes beyond those of "now" and the window edges among all nodes come
    back as the last two items; the caller appends them without touching a
    v1 count (graph_payload.append_nodes / add_edge_fields)."""
    ctx_args = [context] if context else []
    focus_row = await conn.fetchrow(
        "SELECT id, kind, title, context, created_at, updated_at FROM nodes "
        "WHERE id = $1::uuid AND status = 'active'"
        + (" AND context = $2" if context else ""),
        focus, *ctx_args)
    if focus_row is None or is_secret_kind(focus_row["kind"]):
        return [], [], False, [], []

    visible, truncated = await _ego_bfs(conn, focus_row, depth, context, cap,
                                        edges_active_clause("$2"), as_of)
    edge_rows = await conn.fetch(
        f"SELECT {EDGE_COLS} FROM edges e "
        f"WHERE {edges_active_clause('$2')} AND e.src_id = ANY($1::uuid[]) "
        f"AND e.dst_id = ANY($1::uuid[])", [n["id"] for n in visible], as_of)
    edges = [edge_row(r) for r in edge_rows]
    if not window:
        return visible, edges, truncated, [], []
    reach, _cut = await _ego_bfs(conn, focus_row, depth, context, cap,
                                 window_pred("$2"), WINDOW_DAYS)
    have = {n["id"] for n in visible}
    extra = [n for n in reach if n["id"] not in have]
    past = await window_edges(conn, [n["id"] for n in visible + extra])
    return visible, edges, truncated, extra, past


async def _pulse_context(conn: asyncpg.Connection, user_id: str,
                        node_ids: list[str] | None = None,
                        ) -> tuple[ProjectMembership, datetime | None, datetime]:
    """Project membership, effective visit marker and now for the Puls v3
    node fields. Read-only: only /pulse moves the marker (Puls v3 B1).
    `node_ids` (ego mode): membership for these nodes only."""
    if node_ids is None:
        proj_of, _visible, _projects = await _project_index(conn)
    else:
        proj_of = await ego_membership(conn, node_ids)
    now = await conn.fetchval("SELECT now()")
    since = marker_since(await read_pulse_seen(conn, user_id), now)
    return proj_of, since, now


@router.get("/api/graph")
async def api_graph(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """v1 /api/graph contract (plexus src/routes/graph_payload.ts), mapped to
    ocellio's schema: SurrealDB entities → nodes (status='active'), edges with
    from/to/relation → edges src_id/dst_id/label (valid_to IS NULL). Payload
    shape — nodes{id,title,kind,context,edge_count,is_orphan},
    edges{id,source,target,relation}, meta{total_entities,total_edges,
    orphan_count,context,dropped_edges} — is built by graph_payload.py (a
    verbatim port). Security posture: filter_secrets() drops secret-kind nodes
    BEFORE building, so secret titles never leave the server and their edges
    are counted as dropped. ?limit= (clamped 1..5000, default 2000) is an
    ocellio extra; v1 loads the full graph.

    Puls v3 (B7, a40) adds node fields and meta.projects/meta.since on top
    (graph_payload.add_pulse_fields); the v1 fields keep shape and values.
    "New" reads the visit marker without moving it (read_pulse_seen). Ego
    mode also marks every node cross_to_focus (ADR N5, add_focus_cross) for
    the pulse feed expander.

    Graph v3 (B7, a47) adds the edge fields created_at/is_new/cross/
    valid_from/valid_to (add_edge_fields) and meta.as_of_label/timeline;
    ?timeline=1 appends the edges ended in the last 14 days for the
    client-side time travel — in ego mode also the nodes reachable over the
    edges of that window and their edges (review a47) — v1 fields and counts
    stay those of "now".
    """
    auth = await require_session(request, pool)
    context = request.query_params.get("context") or None
    try:
        limit = int(request.query_params.get("limit", "2000"))
    except ValueError:
        limit = 2000
    limit = max(1, min(limit, 5000))

    # Ego mode (UX wave B): ?focus=<uuid>&depth=1..3 returns the complete
    # induced subgraph around one node. Malformed focus ids fall back to the
    # global graph rather than erroring; valid non-canonical forms (urn:,
    # braces, uppercase) are normalised so they match row ids and the ::uuid
    # codec.
    focus = normalize_uuid(request.query_params.get("focus"))
    try:
        depth = int(request.query_params.get("depth", "2"))
    except ValueError:
        depth = 2
    depth = max(1, min(depth, 3))

    # Time travel (UX wave C): ?as_of= filters every edge read through the
    # shared temporal clause; nodes stay current (phase 1: edges only). A
    # pure date is the end of that Berlin day (review a47, graph_timeline).
    as_of = parse_graph_as_of(request.query_params.get("as_of"))
    # Graph v3 (a47): ?timeline=1 adds meta.timeline (the 14 slider stages)
    # and — without as_of — the edges ended in the last 14 days (ego mode:
    # the neighbourhood over the edges of those 14 days); the slider steps
    # run on the client (graph_timeline). A point in time (as_of) is already
    # that moment's payload, so it gets the stages only.
    timeline = request.query_params.get("timeline") == "1"
    with_ended = timeline and as_of is None

    if focus:
        async with pool.acquire() as conn:
            nodes, edges, truncated, extra, past = await _ego_subgraph(
                conn, focus, depth, context, limit, as_of, window=with_ended)
            node_ids = [n["id"] for n in nodes + extra]
            proj_of, since, now = await _pulse_context(conn, auth.user_id, node_ids)
        payload = append_nodes(build_graph_payload(nodes, edges, context), extra)
        add_pulse_fields(payload, nodes + extra, proj_of=proj_of, since=since, now=now)
        add_edge_fields(payload, edges, proj_of=proj_of, since=since, now=now, extra=past)
        add_focus_cross(payload, focus, proj_of=proj_of)
        payload["meta"]["focus"] = focus
        payload["meta"]["depth"] = depth
        payload["meta"]["truncated"] = truncated
        _time_meta(payload, as_of=as_of, timeline=timeline, since=since, now=now)
        return apply_security_headers(JSONResponse(content=payload))

    async with pool.acquire() as conn:
        node_rows = await conn.fetch(
            "SELECT id, kind, title, context, created_at, updated_at "
            "FROM nodes WHERE status='active'"
            + (" AND context=$2" if context else "")
            + " ORDER BY updated_at DESC LIMIT $1",
            *([limit, context] if context else [limit]))
        edge_rows = await conn.fetch(
            f"SELECT {EDGE_COLS} FROM edges e WHERE {edges_active_clause('$1')}", as_of)
        ended = await ended_edges(conn) if with_ended else None
        proj_of, since, now = await _pulse_context(conn, auth.user_id)

    nodes = filter_secrets([
        {"id": str(r["id"]), "kind": r["kind"], "title": r["title"],
         "context": r["context"], "created_at": r["created_at"],
         "updated_at": r["updated_at"]} for r in node_rows])
    edges = [edge_row(r) for r in edge_rows]

    payload = add_pulse_fields(build_graph_payload(nodes, edges, context), nodes,
                              proj_of=proj_of, since=since, now=now)
    add_edge_fields(payload, edges, proj_of=proj_of, since=since, now=now, extra=ended)
    payload["meta"]["focus"] = None
    payload["meta"]["depth"] = None
    payload["meta"]["truncated"] = False
    _time_meta(payload, as_of=as_of, timeline=timeline, since=since, now=now)
    resp = JSONResponse(content=payload)
    return apply_security_headers(resp)


@router.get("/api/graph/moved")
async def api_graph_moved(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Graph v3 sidebar "What has moved" (spec §5.6, a47): the pulse feed
    groups since the visit marker (read only), newest first, with the node a
    click selects — graph_moved.moved. Shape: {since, label, groups:[{
    type_group, actor_label, verb, title, more_n, project_id, project_title,
    pj_idx, rel, at, node_id, node_ids}], hidden_n}."""
    auth = await require_session(request, pool)
    async with pool.acquire() as conn:
        data = await moved(conn, auth.user_id)
    return apply_security_headers(JSONResponse(content=data))


@router.get("/api/entities/{node_id}/preview")
async def api_entity_preview(request: Request, node_id: str,
                             pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Hover-preview payload (UX wave D): a light summary for the popover.
    Secret kinds 404 unconditionally — the preview is a convenience surface
    and never renders redacted secret cards, not even for admins."""
    await require_session(request, pool)
    nid = normalize_uuid(node_id)
    not_found = JSONResponse(content={"error": "not_found"}, status_code=404)
    if nid is None:
        return apply_security_headers(not_found)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, kind, title, body, context, status, version, "
            "updated_at FROM nodes WHERE id = $1::uuid", nid)
        if row is None or is_secret_kind(row["kind"]):
            return apply_security_headers(not_found)
        # Count only edges to visible peers — secret-peer edges are invisible
        # on every other surface, and a raw count would signal their
        # existence. Python-side filter on purpose (canonicalisation).
        peer_rows = await conn.fetch(
            "SELECT n.kind FROM edges e "
            "JOIN nodes n ON n.id = CASE WHEN e.src_id = $1::uuid "
            "                            THEN e.dst_id ELSE e.src_id END "
            "WHERE e.valid_to IS NULL "
            "  AND (e.src_id = $1::uuid OR e.dst_id = $1::uuid)", nid)
        edge_count = sum(1 for r in peer_rows if not is_secret_kind(r["kind"]))
    return apply_security_headers(JSONResponse(content={
        "id": str(row["id"]), "title": row["title"], "kind": row["kind"],
        "context": row["context"], "status": row["status"],
        "version": row["version"],
        "updated_at": row["updated_at"].isoformat(),
        "excerpt": strip_markdown(row["body"] or "")[:280],
        "edge_count": edge_count,
    }))


@router.get("/api/search")
async def api_search(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    embedder=Depends(get_embedder),
):
    auth = await require_session(request, pool)
    if _SEARCH_LIMIT.hit(auth.user_id):
        if _SEARCH_REPORT.allow(auth.user_id):
            await emit_auth_event(pool, event_type="rate_limit_hit", user_id=auth.user_id,
                                  ip=real_client_ip(request), source="web",
                                  outcome="failure", detail={"endpoint": "api_search"})
        return apply_security_headers(JSONResponse(
            content={"error": "rate_limited"}, status_code=429,
            headers={"Retry-After": str(int(_SEARCH_LIMIT.window))}))
    q = (request.query_params.get("q") or "").strip()
    try:
        limit = int(request.query_params.get("limit", "8"))
    except ValueError:
        limit = 8
    limit = max(1, min(limit, 20))
    if not q:
        return apply_security_headers(JSONResponse(content={"results": []}))

    # Search window fixed at _SEARCH_TOTAL_LIMIT (the same fuse upper bound as
    # knowledge_data); `limit` (query param, default 8, clamped 1..20) then only
    # slices the palette rows — total/total_capped count the
    # full fuse hit set after the secret filter.
    hits = await search(pool, embedder, q, limit=_SEARCH_TOTAL_LIMIT, rerank=False)
    nodes = filter_secrets([h.node for h in hits])
    total = len(nodes)
    total_capped = total == _SEARCH_TOTAL_LIMIT
    results = []
    for n in nodes[:limit]:
        body = n.get("body") or ""
        results.append({
            "id": str(n["id"]), "kind": n.get("kind"), "context": n["context"],
            "title": n["title"], "snippet": (body[:140] or None)})
    return apply_security_headers(JSONResponse(content={
        "results": results, "total": total, "total_capped": total_capped}))
