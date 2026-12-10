"""Read-only search + browse for the knowledge page (S5-C task 2, knowledge v3 a45).
No write path.

Two modes, the SAME row shape for the template ({id, title, kind, context,
created_at, updated_at, snippet_html, project_id, project_title, pj_idx,
score, rel_w, edge_n, excerpt, version, who}):

- Search mode (q set): delegates to retrieval.search (lexical+vector RRF,
  rerank=False — the knowledge page is not a RAG context) and reads the fused
  top-200 list. Kind and context already filter inside the search (best window per
  filter), project and "seit" afterwards in Python. The RRF score is kept:
  ``rel_w`` is its step of 5 relative to the best hit (spec §5.2,
  relevance bar — not the rank position).
- Browse mode (no q): all matching active nodes (light columns, without
  LIMIT), latest change first, without commits (except ``?kind=commit``). Only
  this way can ``?projekt=`` filter BEFORE pagination and the facets count
  what the list shows.

Facets count WITHIN the hits (plan B8): the project facet before the
project filter (you can switch between projects), kind and context over
the current list. ``total``/``pages`` apply after all filters.

Two project notions (review a45):
- Display project of a row (``● {project}``, colour) as on the
  entity page and in the graph payload: a project node is its own
  project, otherwise the most recently updated project of its active
  ``part_of`` edges (``pulse_data._project_index``).
- Membership for ``?projekt=`` and the project facet: EVERY project of an
  active ``part_of`` edge (the members that "Inhalt nach Art" counts on the
  project page), a project node also belongs to itself. A
  node in two projects appears in both lists and counts in the facet
  for both; "Ohne Projekt" = no membership.

Secret guardrail in two layers as everywhere in the repo: SQL approximation
(``not_secret_sql``) plus ``is_secret_kind`` in Python over every fetched
row — also over the search hits (lexical/vector already filter themselves) and over
the peers of the edge count. A secret never appears in hits and counts in
no facet.
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from ocellio.auth.scope import filter_secrets, is_secret_kind, not_secret_sql
from ocellio.embed.client import Embedder
from ocellio.retrieval.search import search as retrieval_search
from ocellio.web.actors import actor_label, user_names
from ocellio.web.markdown_render import strip_markdown
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_data import _project_index, project_color_idx

# Secret exclusion as an SQL approximation of canonical_key — one wording for all
# SQL paths (auth/scope.not_secret_sql, audit F073). Covers SECRET/Secret/
# se-cret/sec ret etc.
_NOT_SECRET_SQL = not_secret_sql()

# Fuse upper bound of the search: total_capped signals "200+ Treffer" to the UI
# instead of an exact number beyond the fusion window.
_SEARCH_LIMIT = 200

# Excerpt in the expander: same length as /api/entities/{id}/preview.
EXCERPT_CHARS = 280

# Pseudo project of the facet "Ohne Projekt" (?projekt=ohne, as in the pulse).
NO_PROJECT = "ohne"

_BROWSE_COLS = "id, kind, title, context, created_at, updated_at, updated_by, version"
_NO_COMMIT_SQL = "kind IS DISTINCT FROM 'commit'"


def relevance_step(score: float, top: float) -> int:
    """Relevance bar: step of 5 from 0..100 of the RRF score relative to the best
    hit — same rounding as ``pct_step`` (w-N classes), monotonic in the score;
    a hit with score > 0 gets at least 5 (visible)."""
    if top <= 0 or score <= 0:
        return 0
    return max(5, min(100, 5 * round(score / top * 20)))


def home_project(membership: ProjectMembership, node_id: str) -> tuple[str, str] | None:
    """Display project: a project node is its own, otherwise ``primary``."""
    title = membership.titles.get(node_id)
    if title is not None:
        return node_id, title
    return membership.primary.get(node_id)


def project_ids(membership: ProjectMembership, node_id: str) -> frozenset[str]:
    """Membership for ``?projekt=`` and the project facet: the projects of the
    active ``part_of`` edges, a project node also itself."""
    direct = membership.direct.get(node_id, frozenset())
    return direct | {node_id} if node_id in membership.titles else direct


async def load_membership(conn: asyncpg.Connection) -> ProjectMembership:
    membership, _visible, _projects = await _project_index(conn)
    return membership


async def edge_counts(conn: asyncpg.Connection, ids: Iterable[str]) -> dict[str, int]:
    """Active edges per node to visible peers — counted like
    ``/api/entities/{id}/preview`` (``edge_count``) and the entity page:
    secret peers do not count (the number would reveal them), a self-edge
    counts once, the peer status does not matter."""
    wanted = sorted(set(ids))
    counts = dict.fromkeys(wanted, 0)
    if not wanted:
        return counts
    rows = await conn.fetch(
        "SELECT e.src_id::text AS src, e.dst_id::text AS dst, "
        "       s.kind AS src_kind, d.kind AS dst_kind "
        "  FROM edges e JOIN nodes s ON s.id = e.src_id JOIN nodes d ON d.id = e.dst_id "
        " WHERE e.valid_to IS NULL "
        "   AND (e.src_id = ANY($1::uuid[]) OR e.dst_id = ANY($1::uuid[]))", wanted)
    for r in rows:
        if r["src"] in counts and not is_secret_kind(r["dst_kind"]):
            counts[r["src"]] += 1
        if r["dst"] in counts and r["dst"] != r["src"] and not is_secret_kind(r["src_kind"]):
            counts[r["dst"]] += 1
    return counts


async def _highlight_titles(conn: asyncpg.Connection, q: str,
                            ids: list[str]) -> dict[str, str]:
    """ts_headline highlight per id (Postgres equivalent of v1 search::highlight),
    ONLY for the current page instead of the full hit list."""
    if not ids:
        return {}
    rows = await conn.fetch(
        "SELECT id::text AS id, ts_headline('german', title, "
        "websearch_to_tsquery('german', $1), 'StartSel=<mark>, "
        "StopSel=</mark>, HighlightAll=true') AS title "
        "FROM nodes WHERE id = ANY($2::uuid[])",
        q, ids)
    return {r["id"]: r["title"] for r in rows}


def _candidate(node: dict[str, Any], score: float | None) -> dict[str, Any]:
    return {"id": str(node["id"]), "kind": node["kind"], "title": node["title"],
            "context": node["context"], "created_at": node["created_at"],
            "updated_at": node["updated_at"], "updated_by": node.get("updated_by"),
            "version": node.get("version"), "body": node.get("body"), "score": score}


def _is_new(c: dict[str, Any], since: datetime) -> bool:
    # "New entities" like counter 1 in the pulse: created after the marker; commits
    # appear there as pushes, not as entities (resolve_events).
    return c["created_at"] > since and c["kind"] != "commit"


def _facet_counts(values: Iterable[str | None]) -> list[dict[str, Any]]:
    counts = Counter(v for v in values if v)
    return [{"name": k, "n": n} for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def facets_in(base: Sequence[dict[str, Any]], current: Sequence[dict[str, Any]],
              titles: Mapping[str, str]) -> dict[str, Any]:
    """Facets within the hits: projects over ``base`` (before the
    project filter, per membership ``projects``), kind and context over
    ``current`` (the list)."""
    per_project: Counter[str] = Counter()
    orphans = 0
    for c in base:
        if not c["projects"]:
            orphans += 1
        per_project.update(c["projects"])
    projects = [{"id": pid, "title": titles[pid], "pj_idx": project_color_idx(pid), "n": n}
                for pid, n in per_project.items()]
    projects.sort(key=lambda p: (-p["n"], p["title"].lower(), p["id"]))
    return {"projects": projects, "orphans": orphans,
            "kinds": _facet_counts(c["kind"] for c in current),
            "contexts": _facet_counts(c["context"] for c in current)}


async def _browse_candidates(conn: asyncpg.Connection, *, kind: str | None,
                             kontext: str | None, since: datetime | None,
                             ) -> list[dict[str, Any]]:
    """Browse list without commits, unless ``kind`` asks for them explicitly:
    they appear in the pulse as pushes, and the cards of the start view, whose
    "+n weitere →" leads here, show none either (review a45)."""
    clauses = ["status = 'active'", _NOT_SECRET_SQL]
    params: list[Any] = []
    if kind:
        params.append(kind)
        clauses.append(f"kind = ${len(params)}")
    else:
        clauses.append(_NO_COMMIT_SQL)
    if kontext:
        params.append(kontext)
        clauses.append(f"context = ${len(params)}")
    if since is not None:
        params.append(since)
        clauses.append(f"created_at > ${len(params)} AND {_NO_COMMIT_SQL}")
    rows = await conn.fetch(
        f"SELECT {_BROWSE_COLS} FROM nodes WHERE {' AND '.join(clauses)} "
        f"ORDER BY updated_at DESC, id DESC", *params)
    return [_candidate(dict(r), None) for r in rows]


async def _page_details(conn: asyncpg.Connection, rows: list[dict[str, Any]], *,
                        q: str) -> list[dict[str, Any]]:
    """Seiten-Zeilen anreichern: Highlight (Suche), Excerpt, Kantenzahl, Akteur."""
    ids = [c["id"] for c in rows]
    marks = await _highlight_titles(conn, q, ids) if q else {}
    missing = [c["id"] for c in rows if c["body"] is None]
    bodies = {r["id"]: r["body"] for r in await conn.fetch(
        "SELECT id::text AS id, body FROM nodes WHERE id = ANY($1::uuid[])", missing)
    } if missing else {}
    edges = await edge_counts(conn, ids)
    names = await user_names(conn) if any(c["updated_by"] for c in rows) else {}
    out = []
    for c in rows:
        body = c["body"] if c["body"] is not None else bodies.get(c["id"])
        who = c["updated_by"]
        out.append({
            "id": c["id"], "title": c["title"], "kind": c["kind"],
            "context": c["context"], "created_at": c["created_at"],
            "updated_at": c["updated_at"], "snippet_html": marks.get(c["id"]),
            "project_id": c["project_id"], "project_title": c["project_title"],
            "pj_idx": c["pj_idx"], "score": c["score"], "rel_w": c["rel_w"],
            "edge_n": edges.get(c["id"], 0),
            "excerpt": strip_markdown(body or "")[:EXCERPT_CHARS],
            "version": c["version"],
            "who": actor_label(who, names) if who else None,
        })
    return out


async def search_knowledge(pool: asyncpg.Pool, embedder: Embedder, *, q: str | None,
                kind: str | None, kontext: str | None, page: int,
                page_size: int = 25, projekt: str | None = None,
                sort: str | None = None, since: datetime | None = None,
                membership: ProjectMembership | None = None,
                ) -> dict[str, Any]:
    """Search (q set) or browse (no q), uniformly paginated.

    `page` is 0-based. A negative `page` is clamped to 0, `page_size` raised to
    at least 1, a page beyond the range to the last real page.

    - ``projekt``: project id or ``"ohne"`` — post-filter before pagination
      over the membership (``project_ids``), not the display project.
    - ``sort="datum"``: by ``updated_at`` (newest first) instead of relevance;
      browse mode is always sorted by date.
    - ``since``: only active nodes created after it
      (``?seit=besuch``), without commits — the same set as counter 1 "New
      entities" in the pulse.
    - ``membership``: already loaded project assignment of the caller (saves
      the second pass over all nodes), otherwise ``search_knowledge`` loads it itself.

    Return: {hits, total, total_capped, window_capped, page, pages, facets}.
    ``window_capped``: the fusion window (200) was full — a post-filter then
    sees only its hits; ``total_capped``: additionally unfiltered, the UI
    shows "200+ Treffer".
    """
    page = max(0, page)
    page_size = max(1, page_size)
    q = (q or "").strip()

    hits = []
    if q:
        hits = await retrieval_search(
            pool, embedder, q,
            contexts=[kontext] if kontext else None,
            kinds=[kind] if kind else None,
            limit=_SEARCH_LIMIT, rerank=False)
    async with pool.acquire() as conn:
        if membership is None:
            membership = await load_membership(conn)
        if q:
            cands = [_candidate(h.node, float(h.score)) for h in hits]
        else:
            cands = await _browse_candidates(conn, kind=kind, kontext=kontext, since=since)
        cands = filter_secrets(cands)
        if since is not None:
            cands = [c for c in cands if _is_new(c, since)]
        top = max((c["score"] for c in cands if c["score"] is not None), default=0.0)
        for c in cands:
            c["projects"] = project_ids(membership, c["id"])
            home = home_project(membership, c["id"])
            c["project_id"], c["project_title"] = home if home else (None, None)
            c["pj_idx"] = project_color_idx(home[0]) if home else None
            c["rel_w"] = relevance_step(c["score"], top) if c["score"] is not None else None

        if projekt == NO_PROJECT:
            current = [c for c in cands if not c["projects"]]
        elif projekt:
            current = [c for c in cands if projekt in c["projects"]]
        else:
            current = cands
        if q and sort == "datum":
            current = sorted(current, key=lambda c: (c["updated_at"], c["id"]), reverse=True)
        facets = facets_in(cands, current, membership.titles)

        total = len(current)
        pages = math.ceil(total / page_size) if total else 0
        page = min(page, max(0, pages - 1))
        rows = await _page_details(
            conn, current[page * page_size:(page + 1) * page_size], q=q)

    window_capped = bool(q) and len(hits) == _SEARCH_LIMIT
    return {"hits": rows, "total": total,
            "total_capped": window_capped and total == _SEARCH_LIMIT,
            "window_capped": window_capped,
            "page": page, "pages": pages, "facets": facets}


async def knowledge_facets(pool: asyncpg.Pool) -> dict[str, list[dict[str, Any]]]:
    """Kind/context facets (chips + selector) from active, non-secret
    nodes: [{name, n}], each sorted by frequency descending, then name.
    Without commits: a click leads into browse, which does not list them either —
    the number on the chip matches the list behind it (review a45)."""
    async with pool.acquire() as conn:
        kind_rows = await conn.fetch(
            f"SELECT kind, count(*) AS n FROM nodes "
            f"WHERE status = 'active' AND {_NOT_SECRET_SQL} AND {_NO_COMMIT_SQL} "
            f"GROUP BY kind")
        # The context facet selects `kind` TOO, so that the is_secret_kind pass
        # (Python) can act as a second layer — the same two-layer
        # safeguard as the kind facet. Without it, a secret node whose kind
        # escapes the SQL regexp (e.g. "sécret": é drops out → "scret"
        # ≠ 'secret', but canonical_key folds é→e → 'secret') would wrongly
        # count towards its context.
        ctx_rows = await conn.fetch(
            f"SELECT context, kind, count(*) AS n FROM nodes "
            f"WHERE status = 'active' AND {_NOT_SECRET_SQL} AND {_NO_COMMIT_SQL} "
            f"GROUP BY context, kind")
    kinds = [{"name": r["kind"], "n": r["n"]} for r in kind_rows
             if not is_secret_kind(r["kind"])]  # Sicherheitsnetz, s.o.
    ctx_counts: dict[str, int] = {}
    for r in ctx_rows:
        if is_secret_kind(r["kind"]):
            continue  # Sicherheitsnetz, s.o.
        ctx_counts[r["context"]] = ctx_counts.get(r["context"], 0) + r["n"]
    contexts = [{"name": c, "n": n} for c, n in ctx_counts.items()]
    kinds.sort(key=lambda k: (-k["n"], k["name"]))
    contexts.sort(key=lambda c: (-c["n"], c["name"]))
    return {"kinds": kinds, "contexts": contexts}
