"""Read-only aggregations for the cluster dashboard. No write surface.

A "cluster" is a `context` (namespace). The dashboard lists one row per observed
context with: entity count, edge count, last-mutation time, kind distribution,
recent member entities, and a 14-day activity sparkline. Everything is derived
from observed data (no hard-coded context or kind lists); secret-kind nodes are
excluded from every count/list (existence-leak rule), consistent with the rest
of the human shell.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.web.i18n import gettext as _
from ocellio.web.kind_palette import (
    context_accent_idx,
    kind_initial,
    kind_slug,
)

# Freshness bands (by age of a cluster's last_change). Tune in one place.
FRESH_WITHIN = timedelta(hours=24)
STALE_AFTER = timedelta(days=14)
_SPARK_DAYS = 14
_MEMBER_LIMIT = 8
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def freshness(last_change: datetime | None, now: datetime) -> str:
    """Freshness band for a cluster: 'fresh' (<24h) / 'days' (1-14d) / 'stale'
    (>=14d or never)."""
    if last_change is None:
        return "stale"
    age = now - last_change
    if age < FRESH_WITHIN:
        return "fresh"
    if age < STALE_AFTER:
        return "days"
    return "stale"


# Synthetic key for the catch-all "Ohne Projekt" row.
_ORPHAN = "_orphan"


def _project_slug(node_id) -> str:
    """Stable CSS-/data-attr-safe key for a project row, derived from its node
    id (the row<->drawer match + accent hash run off this, never off the title,
    so two projects with the same title still read as distinct rows)."""
    return "p" + str(node_id).replace("-", "")[:12]


async def project_clusters(conn: asyncpg.Connection) -> list[dict]:
    """One row per active kind='project' node, summarising its DIRECT members
    (the active src nodes of its inbound part_of edges), plus a synthetic
    'Ohne Projekt' row aggregating visible non-project nodes that belong to no
    project. This is the dashboard's primary grouping — projects are the unit of
    work; the coarser by-context grouping is no longer surfaced.

    Row shape: {name, slug, accent_idx, entity_count, edge_count, last_change,
    kinds:[{kind,slug,n}], kind_count, members:[{id,title,kind,kind_slug,
    initial}], sparkline:[int*14]} — plus `id` (the project node id; None for
    the orphan row), `context` (the project's namespace; None for the orphan
    row) and `href` (where the row links — the project's detail page, or the
    entities browser for the orphan).

    A project's last_change/sparkline reflect its MEMBERS' activity, not the
    container's own create time, so a freshly-created empty container reads as
    stale (an honest neglect signal rather than a false 'fresh'). A project may
    itself be a member of a parent project (sub-projects), so it appears both as
    its own row and inside its parent's tally — the hierarchy stays visible.
    Rows are sorted by last_change desc.

    SECRET POSTURE (guardrail): every aggregate is derived from the visible
    node set only. `is_secret_kind` canonicalises (SECRET/Se-cret/…), which SQL
    cannot replicate, so the secret filter is applied in Python over the
    fetched rows — never via a SQL `kind='secret'` predicate. Secret-kind nodes
    contribute nothing to any count/list/edge/sparkline; a project whose
    members are all secret reads as empty. Project nodes themselves are never
    secret-kind."""
    node_rows = await conn.fetch(
        "SELECT id, kind, title, context, created_at, updated_at FROM nodes WHERE status='active'")
    visible = [r for r in node_rows if not is_secret_kind(r["kind"])]
    if not visible:
        return []
    vis_ids = {r["id"] for r in visible}
    now = await conn.fetchval("SELECT now()")
    today = now.date()

    proj_ids = {r["id"] for r in visible if r["kind"] == "project"}
    # member_id -> set(project ids it is part_of), visible children only.
    edge_rows = await conn.fetch(
        "SELECT src_id, dst_id FROM edges WHERE valid_to IS NULL AND label='part_of'")
    member_projects: dict = {}
    for e in edge_rows:
        if e["dst_id"] in proj_ids and e["src_id"] in vis_ids:
            member_projects.setdefault(e["src_id"], set()).add(e["dst_id"])

    def _blank(name, slug, pid, ctx, href) -> dict:
        return {"name": name, "slug": slug, "accent_idx": context_accent_idx(slug),
                "id": pid, "context": ctx, "href": href, "entity_count": 0,
                "edge_count": 0, "last_change": None, "created_at": None, "_kinds": {},
                "members": [], "sparkline": [0] * _SPARK_DAYS}

    rows: dict = {}
    for r in visible:
        if r["id"] in proj_ids:
            slug = _project_slug(r["id"])
            rows[r["id"]] = _blank(r["title"], slug, str(r["id"]),
                                   r["context"], f"/entities/{r['id']}")
            rows[r["id"]]["created_at"] = r["created_at"]   # sort "newest"/"oldest"

    # Member tally, newest-first → members[] is recent-first and last_change is
    # the max member change. A non-project node in no project falls to "Ohne
    # Projekt" (materialised on first sight); a parentless project is its own
    # row and is tallied nowhere.
    for r in sorted(visible, key=lambda r: r["updated_at"], reverse=True):
        groups = member_projects.get(r["id"])
        keys = list(groups) if groups else ([_ORPHAN] if r["kind"] != "project" else [])
        for key in keys:
            row = rows.get(key)
            if row is None:
                row = rows[_ORPHAN] = _blank(_("No project"), _ORPHAN, None, None,
                                             "/entities")
            row["entity_count"] += 1
            row["_kinds"][r["kind"]] = row["_kinds"].get(r["kind"], 0) + 1
            if row["last_change"] is None or r["updated_at"] > row["last_change"]:
                row["last_change"] = r["updated_at"]
            if len(row["members"]) < _MEMBER_LIMIT:
                row["members"].append({
                    "id": str(r["id"]), "title": r["title"], "kind": r["kind"],
                    "kind_slug": kind_slug(r["kind"]), "initial": kind_initial(r["kind"])})

    # edge_count: active edges with both endpoints visible and in the same group
    # (same project, or both orphan). A node's groups are its projects, or the
    # orphan bucket if it is in none.
    def _groups(nid):
        return member_projects.get(nid) or ({_ORPHAN} if nid in vis_ids else set())

    for e in await conn.fetch("SELECT src_id, dst_id FROM edges WHERE valid_to IS NULL"):
        s, d = e["src_id"], e["dst_id"]
        if s not in vis_ids or d not in vis_ids:
            continue
        for key in _groups(s) & _groups(d):
            if key in rows:
                rows[key]["edge_count"] += 1

    # last_change (event side) + 14-day sparkline, over member events only (the
    # container's own create event is intentionally NOT counted). Only the
    # sparkline window is read (Puls v3 plan H3): an older event cannot move
    # last_change, because every node event sets updated_at to at least its
    # own time and the member tally above already took the max updated_at.
    evt_rows = await conn.fetch(
        "SELECT target_id, created_at FROM events "
        "WHERE target='node' AND target_id = ANY($1::uuid[]) "
        "AND created_at >= $2", list(vis_ids),
        datetime.combine(today - timedelta(days=_SPARK_DAYS - 1), datetime.min.time(),
                         tzinfo=timezone.utc))
    for e in evt_rows:
        groups = member_projects.get(e["target_id"])
        keys = list(groups) if groups else [_ORPHAN]
        for key in keys:
            row = rows.get(key)
            if row is None:
                continue
            if row["last_change"] is None or e["created_at"] > row["last_change"]:
                row["last_change"] = e["created_at"]
            idx = _SPARK_DAYS - 1 - (today - e["created_at"].date()).days
            if 0 <= idx < _SPARK_DAYS:
                row["sparkline"][idx] += 1

    out = []
    for c in rows.values():
        kinds = sorted(c.pop("_kinds").items(), key=lambda kn: (-kn[1], kn[0]))
        c["kinds"] = [{"kind": k, "slug": kind_slug(k), "n": n} for k, n in kinds]
        c["kind_count"] = len(kinds)
        out.append(c)
    out.sort(key=lambda c: (c["last_change"] is not None, c["last_change"] or _EPOCH),
             reverse=True)
    return out
