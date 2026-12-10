"""Read-only aggregation for the Pulse (S5-A): event feed with condensing,
graph stats, curator status, visit marker. No write path.

Secret guardrail like ledger_data: is_secret_kind is applied in Python over fetched
rows (canonicalization), never as an SQL predicate.

GitHub App (spec 2026-09-09 §6.5): assigned github_pushes rows are mixed in as
push_received events (one item per commit, external link + branch);
events of commit nodes stay out of the feed — the push row stands in for them.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.integrations import github_app
from ocellio.web import timefmt
from ocellio.web.actors import ACTOR_LABEL, system_actor
from ocellio.web.actors import user_names as _user_names
from ocellio.web.i18n import N_, gettext, ngettext
from ocellio.web.ledger_data import freshness
from ocellio.web.pages import _relative
from ocellio.web.project_sets import ProjectMembership, index_from_rows

# event_type → display group. Unknown types fall back to "updated"
# (defensive: new event types do not break the feed). push_received is not an
# events row type but the synthetic type of the github_pushes rows.
TYPE_GROUP: dict[str, str] = {
    "node_created": "created",
    "node_updated": "updated",
    "node_archived": "archived",
    "node_merged": "merged",
    "edge_created": "linked",
    "edge_invalidated": "linked",
    "revert": "reverted",
    "reverted": "reverted",
    "push_received": "pushed",
}

# Group → verb of the feed line for n events, in the UI language (task 06b09311).
GROUP_VERB: dict[str, Callable[[int], str]] = {
    "created": lambda n: ngettext("created %(num)s entity", "created %(num)s entities", n),
    "updated": lambda n: ngettext("updated %(num)s entity", "updated %(num)s entities", n),
    "archived": lambda n: ngettext("archived %(num)s entity", "archived %(num)s entities", n),
    "merged": lambda n: ngettext("ran %(num)s merge", "ran %(num)s merges", n),
    "linked": lambda n: ngettext("changed %(num)s link", "changed %(num)s links", n),
    "reverted": lambda n: ngettext("undid %(num)s change", "undid %(num)s changes", n),
    "pushed": lambda n: ngettext("pushed %(num)s commit", "pushed %(num)s commits", n),
}


def verb_text(type_group: str, n: int) -> str:
    """The verb for n events of a group (unknown groups read as updates)."""
    return GROUP_VERB.get(type_group, GROUP_VERB["updated"])(n) % {"num": n}

_ITEM_CAP = 8
# Groups whose verb counts entities: if the same entity occurs several times,
# the row names the distinct entities and the changes behind them
# (acceptance a43, question 9). Pushes, links, merges and reverts keep
# counting events.
_ENTITY_GROUPS = frozenset({"created", "updated", "archived"})


def group_verb(g: Mapping[str, Any]) -> str:
    """Verb of a feed group — "updated 5 entities", for repeatedly
    changed entities "updated 3 entities · 5 changes". One text
    for Pulse feed, project history, tile and project list."""
    n = g["count"]
    distinct = g.get("distinct", n)
    if g["type_group"] in _ENTITY_GROUPS and distinct < n:
        changes = ngettext("%(num)s change", "%(num)s changes", n) % {"num": n}
        return f"{verb_text(g['type_group'], distinct)} · {changes}"
    return verb_text(g["type_group"], n)


def group_rest(g: Mapping[str, Any]) -> int:
    """"+n" next to the first title: the remaining entities of the group (an entry
    changed several times counts once), otherwise the remaining events."""
    n = g.get("distinct", g["count"]) if g["type_group"] in _ENTITY_GROUPS else g["count"]
    return max(0, n - 1)


# Raw events.source → small feed badge label. agent/mcp are both the
# MCP write path, curator the curator, webhook/import (legacy route) "Webhook",
# github (app webhook + push rows) "GitHub"; unknown sources appear
# raw, None/empty gets no badge.
SOURCE_LABEL: dict[str, str] = {
    "agent": "MCP", "mcp": "MCP",
    "curator": N_("Curator"),
    "webhook": "Webhook", "import": "Webhook",
    "github": "GitHub",
}

def source_label(source: str | None) -> str | None:
    """Display label of the event source (feed badge) or None (no badge)."""
    if not source:
        return None
    if source in SOURCE_LABEL:
        return gettext(SOURCE_LABEL[source])
    if "webhook" in source or "hook" in source:
        return "Webhook"
    return source


# ============================================================================
# Graphic building blocks: project colour wheel, 14-day count (sparklines, Pulse v3)
# ============================================================================
PJ_WHEEL = 5             # size of the project colour wheel (CSS: --pj-0..--pj-4)
BAND_DAYS = 14           # window width of the 14-day count (calendar days)
# Event group → band/segment channel: created/linked/updated stay their own
# channels; all other groups (merged/reverted/archived) bundle into 'other'.
_BAND_CORE: tuple[str, ...] = ("created", "linked", "updated")
BAND_CHANNELS: tuple[str, ...] = ("created", "linked", "updated", "other")


def project_color_idx(project_id: str | None) -> int:
    """Deterministic colour index 0..4 for a project UUID → CSS class
    ``pjb-N`` (project wheel --pj-0..--pj-4). Stable per project: ``int(uuid-hex,16)
    % 5`` — the same colour follows the project everywhere (feed edge, chip dot,
    selector bar). No/invalid project → 0; the caller leaves orphans
    colourless (pj_idx None), so it never uses this fallback as a visible colour."""
    try:
        return UUID(str(project_id)).int % PJ_WHEEL
    except (ValueError, TypeError, AttributeError):
        return 0


def _band_channel(event_type: str) -> str:
    grp = TYPE_GROUP.get(event_type, "updated")
    return grp if grp in _BAND_CORE else "other"


def activity_band(events: list[dict], *, now: datetime,
                  days: int = BAND_DAYS) -> list[dict]:
    """14-day count from resolved events — since Pulse v3 the source of the
    tile sparklines (filtered per project, spec §4.3). Returns exactly
    ``days`` calendar days — oldest → today, EMPTY days included — per day
    ``{date, counts:{created,linked,updated,other}, total}``. ``other`` bundles
    merged+reverted+archived. Day boundaries by Europe/Berlin (ADR N7). Pure
    function: only counts, does not render (the caller sets height classes)."""
    today = timefmt.local_day(now)
    start = today - timedelta(days=days - 1)
    band = [{"date": start + timedelta(days=i),
             "counts": {c: 0 for c in BAND_CHANNELS}, "total": 0}
            for i in range(days)]
    by_date = {d["date"]: d for d in band}
    for e in events:
        d = by_date.get(timefmt.local_day(e["created_at"]))
        if d is None:
            continue                       # outside the window → ignore
        d["counts"][_band_channel(e["event_type"])] += 1
        d["total"] += 1
    return band


def pct_step(value: int, total: int) -> int:
    """5%-rounded percentage step 0..100 (pattern like conf-N) for sparkline heights and
    bar widths. A non-zero value is raised to at least 5 (otherwise the
    segment would be invisible — dataviz rule: non-zero must be visible)."""
    if not total:
        return 0
    pct = 5 * round(value / total * 100 / 5)
    if value and pct < 5:
        pct = 5
    return min(pct, 100)


def condense(events: list[dict]) -> list[dict]:
    """Condenses events (sorted descending) into feed groups. Key:
    (day, actor, group, project, source), the day by Europe/Berlin (ADR
    N7 — day separators in the feed). items newest first, capped at 8 —
    entity groups keep only the newest event per entity, so up to
    eight distinct ones (review a43 on q9: otherwise repetitions filled
    the cap, and the type filter behind "+N more" showed the same entries
    as the expander). count counts all. Groups by latest_at desc.
    Events without a ``source`` field fall back to source None
    backwards-compatibly (no badge). ``distinct`` counts the distinct targets of all events of the
    group (not only the kept ones), ``verb`` is ``group_verb``."""
    groups: dict = {}
    targets: dict = {}
    for e in events:
        tg = TYPE_GROUP.get(e["event_type"], "updated")
        src = e.get("source")
        key = (timefmt.local_day(e["created_at"]), e["actor"], tg,
               e.get("project_id"), src)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "day": key[0], "actor": e["actor"],
                "actor_label": e.get("actor_label") or e["actor"],
                "type_group": tg,
                "project_id": e.get("project_id"),
                "project_title": e.get("project_title"),
                # Project colour ladder (Pulse v2.2, idea 2): colour follows the entity;
                # orphans stay colourless (None → no colour band/dot in the template).
                "pj_idx": project_color_idx(e.get("project_id"))
                if e.get("project_id") else None,
                "source": src, "source_label": source_label(src),
                "count": 0, "latest_at": e["created_at"], "items": []}
        g["count"] += 1
        seen = targets.setdefault(key, set())
        repeat = e.get("target_id") in seen
        seen.add(e.get("target_id"))
        if e["created_at"] > g["latest_at"]:
            g["latest_at"] = e["created_at"]
        if len(g["items"]) < _ITEM_CAP and not (repeat and tg in _ENTITY_GROUPS):
            g["items"].append(e)
    for key, g in groups.items():
        g["distinct"] = len(targets[key])
        g["verb"] = group_verb(g)
    out = list(groups.values())
    out.sort(key=lambda g: g["latest_at"], reverse=True)
    return out


async def _project_index(conn: asyncpg.Connection,
                         ) -> tuple[ProjectMembership, dict, dict]:
    """(project membership, visible nodes id→row, active project nodes id→row).
    For the feed resolution ALL nodes are fetched — every status, also
    archived/merged: otherwise the whole event history of a node would vanish
    the moment it is archived and node_archived could never render. The only
    exception remains the secret guardrail (in Python, never as an SQL predicate). The
    project assignment still runs only via ACTIVE part_of edges to ACTIVE
    project nodes; the active project map is returned in addition so that the
    facets can list projects WITHOUT window activity too (Pulse v2.1).
    The membership carries single project (feed) AND project sets (cross, B2)."""
    node_rows = await conn.fetch(
        "SELECT id, kind, title, context, status, updated_at FROM nodes")
    part_of = await conn.fetch(
        "SELECT src_id, dst_id FROM edges WHERE valid_to IS NULL AND label='part_of'")
    return index_from_rows(node_rows, part_of)


async def _project_of(conn: asyncpg.Connection) -> tuple[dict, dict, dict]:
    """(node_id→(proj_id, proj_title), visible nodes, active project nodes) —
    the single assignment (most recently updated project) with UUID keys,
    shape as before Pulse v3 (knowledge_data)."""
    membership, visible, projects = await _project_index(conn)
    proj_of = {UUID(nid): (UUID(pid), title)
               for nid, (pid, title) in membership.primary.items()}
    return proj_of, visible, projects


def _uuid_or_none(raw):
    try:
        return UUID(str(raw))
    except (ValueError, TypeError):
        return None


def _skipped_suffix(commit: dict) -> str:
    """Spec §6.3 no. 5: reference tokens that had no target for the project of the
    push row become visible in the item title — a typo in the
    ``Refs:`` trailer would otherwise only show up in the log. Empty list → no suffix
    (on project rows ``skipped_refs == []`` means "everything resolved")."""
    n = len(commit.get("skipped_refs") or [])
    if not n:
        return ""
    return " · " + ngettext("%(num)s reference not found",
                            "%(num)s references not found", n) % {"num": n}


def push_events(rows: list[dict], projects: dict) -> list[dict]:
    """github_pushes rows (``github_app.recent_pushes``) → feed events, ONE
    item per commit. ``projects`` = active, visible project nodes
    ``{id(str): title}``; rows without an (active) project are dropped — unassigned
    pushes belong on the admin page, never in the Pulse. Commits
    newest first (GitHub delivers oldest first); ``created_at`` is the
    row's ``received_at`` so that a push appears in ONE place in the feed.
    ``target_id`` is the push row id (no node → the template links externally).
    ``refs_n``: resolved references of the commit (Pulse expander "Refs: n")."""
    out: list[dict] = []
    for row in rows:
        pid = str(row["project_id"]) if row.get("project_id") else None
        title = projects.get(pid) if pid else None
        if title is None:
            continue
        commits = row.get("commits") or []
        if isinstance(commits, str):           # defensive: raw jsonb without a codec
            commits = json.loads(commits)
        for c in reversed(commits):
            label = c.get("title") or c.get("short_sha") or "Commit"
            refs_n = len(c.get("refs") or []) - len(c.get("skipped_refs") or [])
            out.append({
                "event_type": "push_received", "target_id": str(row["id"]),
                "title": label + _skipped_suffix(c),
                "kind": "commit", "project_id": pid, "project_title": title,
                "actor": "github", "actor_label": ACTOR_LABEL["github"],
                "source": "github", "created_at": row["received_at"],
                "url": c.get("url") or "", "branch": row.get("branch") or "",
                "refs_n": max(0, refs_n)})
    return out


# Upper bound of raw events per resolution. Before a38 it was 500 — and those counted
# BEFORE discarding the commit events, so GitHub push floods cut off the 14-day
# window. When the limit applies, the resolution carries truncated=True.
EVENT_LIMIT = 5000


class ResolvedEvents(tuple[list[dict], dict[str, str]]):
    """Result of ``resolve_events``: stays the 2-tuple ``(events,
    active_projects)`` — existing callers unpack unchanged — and additionally
    carries ``truncated``: the event limit applied, older events
    of the window are missing; as well as ``proj_of`` (Pulse v3 B2): the project membership
    of THIS resolution — cross edges (B5) and graph nodes (B7) read it too,
    instead of loading nodes and part_of edges a second time. None only for
    a construction without resolution (legacy callers, tests)."""

    truncated: bool
    proj_of: ProjectMembership | None

    def __new__(cls, events: list[dict], active_projects: dict[str, str], *,
                truncated: bool, proj_of: ProjectMembership | None = None,
                ) -> ResolvedEvents:
        obj = super().__new__(cls, (events, active_projects))
        obj.truncated = truncated
        obj.proj_of = proj_of
        return obj

    def __getnewargs_ex__(self) -> tuple[tuple[list[dict], dict[str, str]],
                                         dict[str, object]]:
        # copy/deepcopy/pickle would otherwise call tuple.__getnewargs__ →
        # __new__(cls, tuple(self)) without truncated → TypeError.
        return (self[0], self[1]), {"truncated": self.truncated,
                                    "proj_of": self.proj_of}


# ADR G3: revoked (edge_invalidated) and withdrawn (revert onto an
# edge) connections stay invisible in the Pulse feed — visible only in the edge
# explorer. Since the ends come from the edges table, they would be resolvable.
# In addition the edge_created of an edge that no longer exists vanishes
# (edges.valid_to set: invalidated, withdrawn, ended by a
# merge); an edge reactivated via revert counts again.
_HIDDEN_EDGE_EVENTS = frozenset({"edge_invalidated", "revert"})


def _edge_ends(r: asyncpg.Record) -> tuple[UUID | None, UUID | None]:
    """Ends of an edge event from the ``edges`` table (Pulse v3 B2): a
    merge re-hangs edges without writing an edge event — the payload of
    edge_created then names the old end. Only an event without an edge row
    (legacy/import data) falls back to the payload; the SQL prefilter takes
    the same path (COALESCE) so it never excludes more than this loop."""
    if r["edge_src"] is not None:
        return r["edge_src"], r["edge_dst"]
    raw = r["payload"]
    p = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    return _uuid_or_none(p.get("src_id")), _uuid_or_none(p.get("dst_id"))


async def resolve_events(conn: asyncpg.Connection, *, days: int = 14,
                         limit: int = EVENT_LIMIT) -> ResolvedEvents:
    """One-time resolution of the raw events of the last `days` days into feed event
    dicts (unfiltered, uncondensed, newest first) together with the map of ALL active,
    visible project nodes ``{id(str): title}`` — as ``ResolvedEvents``
    (2-tuple plus ``truncated`` if more than ``limit`` raw events passed
    the prefilter; the newest remain; plus ``proj_of``).

    Feed (``pulse_feed``) AND facets (``feed_facets``) derive from THIS
    one pass — there is deliberately no second node/edge/event walk:
    otherwise the facet count of a project could deviate from the feed
    actually shown (DRY contract Pulse v2.1).

    Edge events (Pulse v3 B2): ends from the edges table (``_edge_ends``);
    in addition ``dst_project_id``/``dst_project_title`` (display project of the
    other side) and ``is_cross`` per ADR N5 (project sets disjoint, sub-project
    counts one level towards the parent project). edge_invalidated/revert on edges
    stay invisible (ADR G3).

    Node events carry ``target_status``, the node's status today:
    counter 1 "New entities" counts only what is still active (``new_since``,
    acceptance a45 question 5), the feed shows every event.

    GitHub App: assigned ``github_pushes`` rows of the window are mixed in as
    ``push_received`` events (one item per commit, ``push_events``).
    Events of commit nodes (node events with kind 'commit', edge events with
    a commit as source) are LEFT OUT — the push row stands in for them in the feed;
    /audit keeps them. Actor label: ``ACTOR_LABEL`` (github/curator) before the
    user resolution, otherwise the raw actor."""
    membership, visible, projects = await _project_index(conn)
    user_names = await _user_names(conn)
    active_projects = {str(nid): row["title"] for nid, row in projects.items()}
    # Prefilter: what the loop below discards anyway must not use up the LIMIT
    # — otherwise every push flood (one node_created per commit, one
    # edge_created per edge) cuts off the window. Only targets other than
    # node/edge and events of commit nodes are excluded: node event on a commit
    # or edge with a commit as source — source as in the loop from the
    # edges table, without an edge row from the payload (``_edge_ends``) — never
    # more than the loop discards. Deliberately NOT via source='github': commit
    # events also arise outside the app (archiving, linking, revert
    # by an agent). No secret predicate in SQL, the guardrail stays in Python.
    # LIMIT+1 shows whether the limit applied. seq breaks ties in the
    # timestamp (node + part_of in one transaction) — otherwise the
    # query plan would decide the order of the feed rows.
    rows = await conn.fetch(
        "SELECT e.event_type, e.target, e.target_id, e.payload, e.actor, "
        "e.created_at, e.source, ed.src_id AS edge_src, ed.dst_id AS edge_dst, "
        "ed.valid_to AS edge_valid_to "
        "FROM events e "
        "LEFT JOIN edges ed ON e.target = 'edge' AND ed.id = e.target_id "
        "WHERE e.created_at > now() - make_interval(days => $1) "
        "AND e.target IN ('node', 'edge') "
        "AND NOT EXISTS (SELECT 1 FROM nodes c WHERE c.kind = 'commit' "
        "AND c.id::text = CASE e.target WHEN 'node' THEN e.target_id::text "
        "ELSE COALESCE(ed.src_id::text, e.payload->>'src_id') END) "
        "ORDER BY e.created_at DESC, e.seq DESC LIMIT $2", days, limit + 1)
    truncated = len(rows) > limit
    events: list[dict] = []
    for r in rows[:limit]:
        extra: dict = {}
        if r["target"] == "node":
            node = visible.get(r["target_id"])
            # commit nodes are ALWAYS skipped: every app push writes
            # a push row that stands in for its commits in the feed (spec §8).
            # If a push belongs to no project, its push row drops out of the
            # Pulse (recent_pushes: project_id IS NOT NULL) and its commits
            # stay completely silent — deliberately accepted: they stay visible on
            # the admin page ("Not assigned") and in /audit; remedy =
            # assign the repo to a project.
            if node is None or node["kind"] == "commit":
                continue  # secret/deleted/unknown → never; commit → push row stands in
            pid, ptitle = membership.primary.get(str(node["id"]), (None, None))
            title, kind, anchor = node["title"], node["kind"], str(node["id"])
            extra = {"target_status": node["status"]}
        elif r["target"] == "edge":
            if r["event_type"] in _HIDDEN_EDGE_EVENTS or r["edge_valid_to"] is not None:
                continue
            src_id, dst_id = _edge_ends(r)
            src, dst = visible.get(src_id), visible.get(dst_id)
            if src is None or dst is None or src["kind"] == "commit":
                continue
            pid, ptitle = membership.primary.get(str(src["id"]), (None, None))
            title, kind, anchor = f"{src['title']} ↔ {dst['title']}", "edge", str(src["id"])
            other = membership.home(dst["id"])
            extra = {"dst_project_id": other[0] if other else None,
                     "dst_project_title": other[1] if other else None,
                     "is_cross": membership.is_cross(src["id"], dst["id"])}
        else:
            continue
        actor = r["actor"]
        events.append({
            "event_type": r["event_type"], "target_id": anchor, "title": title,
            "kind": kind, "project_id": pid, "project_title": ptitle,
            "actor": actor,
            "actor_label": system_actor(actor) or user_names.get(actor, actor),
            "source": r["source"], "created_at": r["created_at"], **extra})
    pushes = await github_app.recent_pushes(conn, days=days)
    events.extend(push_events(pushes, active_projects))
    # Stable sort: equal timestamps (all commits of a push) keep
    # their order — newest commit first, see push_events.
    events.sort(key=lambda e: e["created_at"], reverse=True)
    return ResolvedEvents(events, active_projects, truncated=truncated,
                          proj_of=membership)


def filter_events(events: list[dict], *, project_id: str | None = None,
                  actor: str | None = None,
                  type_group: str | None = None) -> list[dict]:
    """Applies the three combinable filters (projekt/akteur/typ) to the already
    resolved events — WITHOUT condensing. ``project_id='ohne'`` is the
    special value "without project assignment" (project_id is None); every other value
    compares the resolved project_id exactly.

    The tile sparklines (Pulse v3) need the filtered RAW events (day
    count); the feed additionally condenses the same list — one filter path."""
    out = events
    if actor:
        out = [e for e in out if e["actor"] == actor]
    if project_id == "ohne":
        out = [e for e in out if e["project_id"] is None]
    elif project_id:
        out = [e for e in out if e["project_id"] == project_id]
    if type_group:
        out = [e for e in out
               if TYPE_GROUP.get(e["event_type"], "updated") == type_group]
    return out


def _filter_condense(events: list[dict], *, project_id: str | None = None,
                     actor: str | None = None,
                     type_group: str | None = None) -> list[dict]:
    """``filter_events`` + Verdichtung (Feed-Pfad)."""
    return condense(filter_events(events, project_id=project_id, actor=actor,
                                  type_group=type_group))


async def pulse_feed(conn, *, days: int = 14, limit: int = EVENT_LIMIT,
                     project_id: str | None = None, actor: str | None = None,
                     type_group: str | None = None,
                     resolved: tuple[list[dict], dict[str, str]] | None = None,
                     ) -> list[dict]:
    """Condensed event feed of the last `days` days (newest first); the
    filters projekt/akteur/typ are combinable. `resolved` shares the ONE
    event resolution with the facets (see ``resolve_events``); without it, it resolves
    itself — for callers without facets (project history S5-B)."""
    if resolved is None:
        resolved = await resolve_events(conn, days=days, limit=limit)
    events, _ = resolved
    return _filter_condense(events, project_id=project_id, actor=actor,
                            type_group=type_group)


async def feed_facets(conn, *, days: int = 14, now: datetime | None = None,
                      resolved: tuple[list[dict], dict[str, str]] | None = None,
                      ) -> dict:
    """Filter facets from the SAME event resolution as the feed (no second
    resolution path — otherwise the facet would count differently from the feed shown):

    - ``actors``: observed actors (``value`` = raw UUID/name for the filter,
      ``label`` resolved display name), sorted by label.
    - ``projects``: ALL active project nodes (also without window activity) as
      ``{id, title, count, latest_rel, freshness}``. ``count`` = events of the
      window assigned to the project; ``freshness``/``latest_rel`` from the
      newest such event (freshness ``'stale'`` and latest_rel ``None`` without
      activity). Sort: count desc, then title.
    - ``orphan_count``: events without project assignment; ``total_count``: all events.
    - ``truncated``: the event limit of the resolution applied (counters and
      feed then do not cover the whole window); a plain tuple as
      `resolved` counts as untruncated.

    `resolved` shares the resolution with the feed; without it, it resolves itself."""
    if resolved is None:
        resolved = await resolve_events(conn, days=days)
    events, active_projects = resolved
    truncated = isinstance(resolved, ResolvedEvents) and resolved.truncated
    if now is None:
        now = await conn.fetchval("SELECT now()")
    # Deduplicate actors from the visible events (label is already resolved).
    actors_seen: dict[str, str] = {}
    for e in events:
        actors_seen.setdefault(e["actor"], e["actor_label"])
    actors = [{"value": a, "label": lbl}
              for a, lbl in sorted(actors_seen.items(), key=lambda kv: kv[1])]
    # Count + newest event time per assigned project; orphans separately.
    agg: dict[str, tuple[int, datetime | None]] = {}
    orphan_count = 0
    for e in events:
        pid = e["project_id"]
        if pid is None:
            orphan_count += 1
            continue
        cnt, latest = agg.get(pid, (0, None))
        if latest is None or e["created_at"] > latest:
            latest = e["created_at"]
        agg[pid] = (cnt + 1, latest)
    projects = []
    for pid, title in active_projects.items():
        cnt, latest = agg.get(pid, (0, None))
        projects.append({
            "id": pid, "title": title, "count": cnt,
            "pj_idx": project_color_idx(pid),   # project colour ladder (idea 2)
            "latest_rel": _relative(latest, now) if latest is not None else None,
            "freshness": freshness(latest, now)})
    projects.sort(key=lambda p: (-p["count"], p["title"]))
    return {"actors": actors, "projects": projects,
            "orphan_count": orphan_count, "total_count": len(events),
            "truncated": truncated}


async def graph_stats(conn) -> dict:
    """Whole-graph numbers for the footer (extracted from the old dashboard).

    ``edge_count`` counts only active edges between active, visible nodes —
    an edge to a secret node would otherwise betray its existence via the
    number. As everywhere here: SQL groups by the kinds of both ends,
    is_secret_kind (canonicalization) decides in Python."""
    kind_rows = await conn.fetch(
        "SELECT kind, count(*) AS n FROM nodes WHERE status='active' GROUP BY kind")
    visible = [(r["kind"], r["n"]) for r in kind_rows if not is_secret_kind(r["kind"])]
    edge_rows = await conn.fetch(
        "SELECT s.kind AS src_kind, d.kind AS dst_kind, count(*) AS n FROM edges e "
        "JOIN nodes s ON s.id = e.src_id AND s.status = 'active' "
        "JOIN nodes d ON d.id = e.dst_id AND d.status = 'active' "
        "WHERE e.valid_to IS NULL GROUP BY s.kind, d.kind")
    registry = await conn.fetch(
        "SELECT scope, name FROM schema_registry WHERE scope IN ('kind','relation')")
    return {
        "entity_count": sum(n for _, n in visible),
        "edge_count": sum(r["n"] for r in edge_rows
                          if not is_secret_kind(r["src_kind"])
                          and not is_secret_kind(r["dst_kind"])),
        "kind_count": sum(1 for r in registry
                          if r["scope"] == "kind" and not is_secret_kind(r["name"])),
        "relation_count": sum(1 for r in registry if r["scope"] == "relation"),
        "user_count": await conn.fetchval("SELECT count(*) FROM users"),
    }


async def curator_status(conn) -> dict:
    return {
        "queue_pending": await conn.fetchval(
            "SELECT count(*) FROM curator_queue WHERE processed_at IS NULL"),
        "actions_7d": await conn.fetchval(
            "SELECT count(*) FROM events WHERE source='curator' "
            "AND created_at > now() - interval '7 days'"),
    }


async def touch_pulse_seen(conn, user_id, *, gap_minutes: int = 30):
    """Read + advance the marker, atomically. Returns: marker (prev) or None.
    The only write action of the web shell's read paths — only /pulse calls it,
    and BEFORE counting (Pulse v3 B1); all other pages only read."""
    row = await conn.fetchrow(
        """UPDATE users SET
             pulse_seen_prev = CASE
               WHEN pulse_seen_last IS NULL
                    OR pulse_seen_last < now() - make_interval(mins => $2)
               THEN pulse_seen_last ELSE pulse_seen_prev END,
             pulse_seen_last = now()
           WHERE id = $1::uuid
           RETURNING pulse_seen_prev""", user_id, gap_minutes)
    return row["pulse_seen_prev"] if row else None


async def read_pulse_seen(conn: asyncpg.Connection, user_id: str) -> datetime | None:
    """Only read the marker (``pulse_seen_prev``) — for all pages except /pulse
    (Pulse v3 B1): "new" means the same everywhere, and only the Pulse visit
    advances the marker. Unknown user or never visited → None."""
    return await conn.fetchval(
        "SELECT pulse_seen_prev FROM users WHERE id = $1::uuid", user_id)


# A marker older than the event window counts like "no marker": the window
# stays 14 days, the label reads "Last 14 days" (spec Pulse v3 §5.1/§7).
MARKER_MAX_AGE = timedelta(days=14)


def marker_since(marker: datetime | None, now: datetime) -> datetime | None:
    """Effective "new since" point in time: the marker as long as it lies in the 14-day
    window, otherwise None (= whole window, "Last 14 days")."""
    if marker is None or marker < now - MARKER_MAX_AGE:
        return None
    return marker


def window_start(marker: datetime | None, now: datetime) -> datetime:
    """Start of the "new since" window: the effective marker, otherwise 14 days ago.
    For sources without their own window (B5 cross edges, graph nodes) — a
    ``since=None`` would mean "since the beginning" there."""
    return marker_since(marker, now) or now - MARKER_MAX_AGE
