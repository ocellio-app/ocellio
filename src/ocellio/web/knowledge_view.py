"""View of the knowledge page (Knowledge v3 a45, spec 2026-09-29 §5.2). Read-only.

The route stays ``pages.entities_list``; the hit rows are built there by
``_knowledge_row`` (XSS boundary: ``_render_title``). Here: read filters, load data,
and prepare the landing view, facets, active tokens, result line and empty state
for the template.

Marker rule (plan B1): the page only reads ``users.pulse_seen_prev``
(``read_pulse_seen``), only /pulse writes it. Without a marker, or with one more
than 14 days old, the landing view shows "Recently changed" (plan B8), while
``?seit=besuch`` — target of counter 1 "New entities" in the Pulse — takes, like
the counter, the last 14 days. List and counter show the same set: entities
created after the marker that are still active and visible (acceptance a45
question 5).
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import asyncpg

from ocellio.embed.client import Embedder
from ocellio.web import timefmt
from ocellio.web.deps import normalize_uuid
from ocellio.web.i18n import gettext as _
from ocellio.web.i18n import ngettext
from ocellio.web.kind_palette import KIND_INITIALS, kind_initial, kind_slug
from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_side import int_text
from ocellio.web.pulse_data import (
    graph_stats,
    marker_since,
    pct_step,
    read_pulse_seen,
    window_start,
)
from ocellio.web.knowledge_data import (
    NO_PROJECT,
    load_membership,
    search_knowledge,
    knowledge_facets,
)
from ocellio.web.knowledge_start import hubs, latest, recent_by_project, skills

PAGE_SIZE = 25
QUICK_KINDS = 7              # quick filter: the seven most common kinds
SORT_DATUM = "datum"
SEIT_BESUCH = "besuch"
_SEITE_MAX = 1_000_000       # parse limit (formerly the OFFSET int8 guard), see search_knowledge()

Href = Callable[..., str]


@dataclass(frozen=True)
class Filters:
    """Query params of /entities (spec §7), normalized."""

    q: str = ""
    kind: str | None = None
    kontext: str | None = None
    projekt: str | None = None
    sort: str | None = None
    seit: str | None = None
    seite: int = 1

    @property
    def active(self) -> bool:
        return bool(self.q or self.kind or self.kontext or self.projekt or self.seit)


def parse_filters(params: Mapping[str, str]) -> Filters:
    """``seite`` is 1-indexed externally, clamped to 1..1e6; ``projekt`` is a
    project UUID or ``ohne``; ``sort`` only ``datum``, ``seit`` only ``besuch``."""
    try:
        seite = int(params.get("seite") or 1)
    except ValueError:
        seite = 1
    raw = params.get("projekt") or None
    return Filters(
        q=(params.get("q") or "").strip(),
        kind=params.get("kind") or None,
        kontext=params.get("kontext") or None,
        projekt=NO_PROJECT if raw == NO_PROJECT else normalize_uuid(raw),
        sort=SORT_DATUM if params.get("sort") == SORT_DATUM else None,
        seit=SEIT_BESUCH if params.get("seit") == SEIT_BESUCH else None,
        seite=max(1, min(seite, _SEITE_MAX)))


def edges_label(n: int) -> str:
    """"1 edge" / "3 edges" with a no-break space — number and word never
    break apart (a41 lesson)."""
    return ngettext("%(num)s\u00a0edge", "%(num)s\u00a0edges", n) % {"num": n}


def rel(dt: datetime, now: datetime) -> str:
    """Time label of a list row (timefmt, never ISO)."""
    return timefmt.fmt_ago(dt, now=now)


def _row(r: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """Row of the landing view (link to the entity). The meta line separates with
    a no-break space before "·" — on mobile it never breaks before a separator."""
    meta = [r["kind"] or "—"] + ([r["who"]] if r.get("who") else [])
    return {**r, "kind_slug": kind_slug(r["kind"]), "kind_initial": kind_initial(r["kind"]),
            "rel": rel(r["updated_at"], now),
            "meta": "\u00a0· ".join(meta + [edges_label(r["edge_n"])])}


def _group(g: Mapping[str, Any] | None, now: datetime) -> dict[str, Any] | None:
    if g is None:
        return None
    parts = ([_("%(n)s new") % {"n": g["new_n"]}] if g["new_n"] else []) + (
        [_("%(n)s changed") % {"n": g["changed_n"]}] if g["changed_n"] else [])
    return {**g, "sub": " · ".join(parts), "rows": [_row(r, now) for r in g["rows"]]}


async def _landing(conn: asyncpg.Connection, *, since: datetime | None,
                   membership: ProjectMembership, now: datetime) -> dict[str, Any]:
    recent = (await recent_by_project(conn, since=since, membership=membership)
              if since is not None else None)
    if recent is not None and not (recent["groups"] or recent["orphan"]):
        recent = None
    return {
        "groups": [_group(g, now) for g in recent["groups"]] if recent else [],
        "orphan": _group(recent["orphan"], now) if recent else None,
        "more_projects": recent["more_projects"] if recent else 0,
        "latest": [] if recent else [_row(r, now) for r in await latest(conn, limit=10)],
        "hubs": [{**h, "kind_slug": kind_slug(h["kind"]), "kind_initial": kind_initial(h["kind"])}
                 for h in await hubs(conn, limit=4)],
        "skills": await skills(conn),
    }


async def load(pool: asyncpg.Pool, embedder: Embedder, f: Filters, *,
               user_id: str) -> dict[str, Any]:
    """All data of a request: marker (read only), header counts, then
    either the landing view with global kind/context counts (quick filter,
    context picker — only visible there) or the search. An unknown
    ``?projekt=`` is ignored."""
    global_facets = None if f.active else await knowledge_facets(pool)
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        marker = await read_pulse_seen(conn, user_id)
        stats = await graph_stats(conn)
        membership = await load_membership(conn)
        if f.projekt not in (None, NO_PROJECT) and f.projekt not in membership.titles:
            f = replace(f, projekt=None)
        eff = marker_since(marker, now)
        start = window_start(marker, now)
        landing = None if f.active else await _landing(conn, since=eff,
                                                       membership=membership, now=now)
    result = None
    if f.active:
        result = await search_knowledge(pool, embedder, q=f.q or None, kind=f.kind, kontext=f.kontext,
                             page=f.seite - 1, page_size=PAGE_SIZE, projekt=f.projekt,
                             sort=f.sort, since=start if f.seit else None,
                             membership=membership)
    return {"f": f, "now": now, "eff": eff, "start": start, "stats": stats,
            "global_facets": global_facets, "landing": landing, "result": result,
            "project_titles": membership.titles}


def _since_label(data: Mapping[str, Any]) -> str:
    eff = data["eff"]
    return (_("since %(when)s") % {"when": timefmt.fmt_when(eff, now=data["now"])} if eff
            else _("in the last 14 days"))


def _project_label(f: Filters, titles: Mapping[str, str]) -> str | None:
    if f.projekt == NO_PROJECT:
        return _("No project")
    return titles.get(f.projekt) if f.projekt else None


def tokens(data: Mapping[str, Any], href: Href) -> list[dict[str, str]]:
    """Active filters as removable × tokens; × removes exactly this param."""
    f: Filters = data["f"]
    out = []
    if f.q:
        out.append({"label": f"„{f.q}“", "href": href(q="")})
    project = _project_label(f, data["project_titles"])
    if project:
        out.append({"label": project, "href": href(projekt="")})
    if f.kind:
        out.append({"label": f.kind, "href": href(kind="")})
    if f.kontext:
        out.append({"label": f.kontext, "href": href(kontext="")})
    if f.seit:
        out.append({"label": _("New %(since)s") % {"since": _since_label(data)},
                    "href": href(seit="")})
    return out


def facet_view(data: Mapping[str, Any], href: Href) -> dict[str, Any]:
    """Right column of the search: project, kind, context — counts within the
    hits (``search_knowledge``), one click sets the filter, a second removes it."""
    f: Filters = data["f"]
    fac = data["result"]["facets"]
    projects = [{**p, "active": f.projekt == p["id"],
                 "href": href(projekt="" if f.projekt == p["id"] else p["id"])}
                for p in fac["projects"]]
    if fac["orphans"]:
        projects.append({"id": NO_PROJECT, "title": _("No project"), "pj_idx": None,
                         "n": fac["orphans"], "active": f.projekt == NO_PROJECT,
                         "href": href(projekt="" if f.projekt == NO_PROJECT else NO_PROJECT)})
    total = sum(k["n"] for k in fac["kinds"])
    kinds = [{**k, "slug": kind_slug(k["name"]), "initial": kind_initial(k["name"]),
              "w": pct_step(k["n"], total), "active": f.kind == k["name"],
              "href": href(kind="" if f.kind == k["name"] else k["name"])}
             for k in fac["kinds"]]
    contexts = [{**c, "active": f.kontext == c["name"],
                 "href": href(kontext="" if f.kontext == c["name"] else c["name"])}
                for c in fac["contexts"]]
    return {"projects": projects, "kinds": kinds, "contexts": contexts}


def result_line(data: Mapping[str, Any]) -> dict[str, Any]:
    """Number and words of the result line ("12 new entries since …",
    "34 results for "q"", "200+ results")."""
    f: Filters = data["f"]
    res = data["result"]
    n = res["total"]
    if f.seit and not f.q:
        # Without another filter the same number as counter 1 in the Pulse (acceptance a45
        # question 5: both now count only active entities).
        return {"count": ngettext("%(n)s new entry", "%(n)s new entries", n) % {"n": int_text(n)},
                "rest": _since_label(data), "note": None}
    count = (_("200+ results") if res["total_capped"]
             else ngettext("%(n)s result", "%(n)s results", n) % {"n": int_text(n)})
    note = (_("among the best 200") if res["window_capped"] and not res["total_capped"]
            else None)
    return {"count": count, "rest": None, "note": note}


def empty_text(data: Mapping[str, Any]) -> dict[str, Any]:
    """Empty state: names the active filters and offers the reset (a41 lesson)."""
    f: Filters = data["f"]
    named = []
    project = _project_label(f, data["project_titles"])
    if project:
        named.append(_("project %(p)s") % {"p": project})
    if f.kind:
        named.append(_("type %(k)s") % {"k": f.kind})
    if f.kontext:
        named.append(_("context %(c)s") % {"c": f.kontext})
    if f.seit:
        named.append(_("new %(since)s") % {"since": _since_label(data)})
    lead = _("No results for “%(q)s”") % {"q": f.q} if f.q else _("No entries")
    return {"lead": lead, "filters": " · ".join(named),
            "reset": ("/entities?" + urlencode([("q", f.q)])) if (f.q and named)
            else "/entities"}


def context(data: Mapping[str, Any], href: Href) -> dict[str, Any]:
    """Template context without the hit rows (those are built by pages._knowledge_row)."""
    f: Filters = data["f"]
    stats = data["stats"]
    ctx: dict[str, Any] = {
        "f": f,
        "head_stats": [ngettext("%(num)s entity", "%(num)s entities", stats["entity_count"])
                       % {"num": int_text(stats["entity_count"])},
                       ngettext("%(num)s connection", "%(num)s connections",
                                stats["edge_count"]) % {"num": int_text(stats["edge_count"])},
                       ngettext("%(num)s kind", "%(num)s kinds", stats["kind_count"])
                       % {"num": int_text(stats["kind_count"])}],
        "landing": data["landing"], "result": data["result"],
        "marker_label": (timefmt.fmt_when(data["eff"], now=data["now"])
                         if data["eff"] else None),
        "tokens": tokens(data, href), "href": href, "edges_label": edges_label,
        "initials_json": json.dumps(KIND_INITIALS, ensure_ascii=False, sort_keys=True),
    }
    if data["global_facets"] is not None:
        kinds = data["global_facets"]["kinds"]
        ctx.update(facets=data["global_facets"], kind_total=sum(k["n"] for k in kinds),
                   quick_kinds=[{**k, "slug": kind_slug(k["name"])}
                                for k in kinds[:QUICK_KINDS]])
    if data["result"] is not None:
        ctx.update(fv=facet_view(data, href), line=result_line(data),
                   empty=empty_text(data))
    return ctx
