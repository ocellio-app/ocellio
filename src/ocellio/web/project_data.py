"""Read-only aggregation for the projects tab (S5-B): list rows with freshness
and "Was zuletzt" line, plus the project detail page. Builds exclusively on
the tested building blocks (ledger_data, pulse_data, integrations.github_app)
— no write path, secret guardrail inherited from the blocks. S5-F: board
normalisation. Task 8 (GitHub App): connection status, German badges,
push status line, commit counter.
"""
from __future__ import annotations

import json

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.integrations import github_app
from ocellio.settings import settings
from ocellio.web.github_text import status_text
from ocellio.web.i18n import N_, ngettext
from ocellio.web.i18n import gettext as _
from ocellio.web.edge_rows import when_short
from ocellio.web.kind_palette import kind_slug
from ocellio.web.ledger_data import freshness, project_clusters
from ocellio.web.pulse_data import (
    ResolvedEvents,
    group_rest,
    group_verb,
    pct_step,
    pulse_feed,
)


def _last_parts(g: dict, now) -> tuple[str, str]:
    """"Was zuletzt" of the project list (spec §5.3) as (text, time): "{actor}
    {verb} — {title} +n" and "{rel}" — like the pulse tile, plus the first
    title of the group. Separate so that the list truncates the text, never the time."""
    first = g["items"][0]["title"] if g["items"] else ""
    rest = group_rest(g)
    more = f" +{rest}" if rest else ""
    what = f" — {first}{more}" if first else ""
    return f"{g['actor_label']} {group_verb(g)}{what}", when_short(g["latest_at"], now)


def _line_from_group(g: dict, now) -> str:
    what, rel = _last_parts(g, now)
    return f"{what} · {rel}"


# ---- Task 8 (GitHub App): connection badge + push status line -------------
# conn_label (github_app.STATUS_LABEL) stays the status vocabulary for MCP and
# status texts; the badge interpolates owner/quiet days and carries the admin
# link target. The template renders the link only for admins (gh_badge macro).
_GITHUB_INSTALLATIONS_URL = "https://github.com/settings/installations"


def conn_badge(status: str, *, owner: str | None = None,
               install_url: str | None = None,
               stale_days: int | None = None) -> dict | None:
    """Badge table (contract project_data): {text, href, external} or None
    for no_repo. Text in the UI language (task 06b09311)."""
    if status == "no_repo":
        return None
    if status == "app_missing":
        return {"text": status_text("app_missing"), "href": "/integrations/github",
                "external": False}
    if status == "not_installed":
        text = (_("Install the GitHub app for %(owner)s") % {"owner": owner} if owner
                else status_text("not_installed"))
        return {"text": text, "href": install_url, "external": True}
    if status == "repo_not_selected":
        return {"text": status_text("repo_not_selected"), "href": _GITHUB_INSTALLATIONS_URL,
                "external": True}
    if status == "installed_no_push":
        return {"text": status_text("installed_no_push"), "href": None, "external": False}
    if status == "connected":
        return {"text": "GitHub ✓", "href": None, "external": False}
    if status == "connected_stale":
        n = settings.webhook_stale_days if stale_days is None else stale_days
        text = ngettext("GitHub ⚠ quiet for %(num)s day",
                        "GitHub ⚠ quiet for %(num)s days", n) % {"num": n}
        return {"text": text, "href": None, "external": False}
    return {"text": "GitHub ⚠", "href": None, "external": False}


def push_line(lp: dict, now) -> str:
    """Status line from the most recent push row: "Letzter Push vor 3 Min · main ·
    3 Commits" (+ "· force-push"). The template appends head title + compare link."""
    n = lp["commit_count"]
    commits = ngettext("%(num)s commit", "%(num)s commits", n) % {"num": n}
    # Time per timefmt (today relative, yesterday, otherwise TT.MM.) — _relative would fall
    # back to ISO in UTC after 30 days.
    last = _("Last push %(when)s") % {"when": when_short(lp["received_at"], now)}
    line = f"{last} · {lp['branch']} · {commits}"
    if lp.get("forced"):
        line += " · force-push"
    return line


def _stale_days(received_at, now) -> int | None:
    """Full days since the last push (None without a push → the badge takes the setting)."""
    if received_at is None:
        return None
    return max(0, int((now - received_at).total_seconds() // 86400))


async def _project_repos(conn) -> dict[str, str | None]:
    """project_id → normalised 'owner/name' (None without a repo or with an unparsable one)."""
    rows = await conn.fetch(
        "SELECT id::text AS id, properties->>'github_repo' AS repo "
        "FROM nodes WHERE status='active' AND kind='project'")
    return {r["id"]: github_app.normalize_repo(r["repo"]) for r in rows}


async def _badge(conn, status: str, *, project_id: str | None, repo: str | None,
                 app: dict | None, now) -> dict | None:
    """Badge of a list row; the quiet days are only loaded afterwards for connected_stale
    (one latest_push query per quiet project, not per row)."""
    owner = github_app.repo_owner(repo) if repo else None
    stale = None
    if status == "connected_stale" and project_id:
        lp = await github_app.latest_push(conn, project_id)
        stale = _stale_days(lp["received_at"], now) if lp else None
    return conn_badge(status, owner=owner,
                      install_url=app["install_url"] if app else None,
                      stale_days=stale)


def moved_at(last_change, latest_event_at):
    """Latest movement of a project for the freshness dot: the younger of
    ``last_change`` (updated_at of the members) and the last feed event —
    edge events do not set updated_at (review a43: otherwise "vor 2 Std"
    next to the dot "< 14 d")."""
    stamps = [t for t in (last_change, latest_event_at) if t is not None]
    return max(stamps) if stamps else None


async def project_rows(conn: asyncpg.Connection, *,
                       resolved: ResolvedEvents | None = None) -> list[dict]:
    """List rows of the projects. ``resolved``: reuse an existing event resolution
    (``pulse_data.resolve_events``) — one resolution per
    request (DRY contract v2.1, plan A3); without it pulse_feed resolves itself."""
    rows = await project_clusters(conn)
    conn_status = await github_app.project_connection_status(conn)
    repos = await _project_repos(conn)
    app = await github_app.get_app(conn)
    task_counts = await _task_counts(conn)
    groups = await pulse_feed(conn, resolved=resolved)
    now = await conn.fetchval("SELECT now()")
    latest: dict = {}
    for g in groups:  # groups are latest_at-desc → first group per project wins
        key = g["project_id"]  # None = orphan activity
        if key not in latest:
            latest[key] = g
    for r in rows:
        g = latest.get(r["id"])
        r["freshness"] = freshness(moved_at(r["last_change"], g["latest_at"] if g else None),
                                   now)
        status = conn_status.get(r["id"], "no_repo")  # Orphan-Row (id None) → no_repo
        r["conn_status"] = status
        r["conn_label"] = status_text(status)
        r["conn_badge"] = await _badge(conn, status, project_id=r["id"],
                                       repo=repos.get(r["id"]), app=app, now=now)
        r["href"] = f"/projects/{r['id']}" if r["id"] else "/entities"
        r["last_line"] = _line_from_group(g, now) if g else None
        r["last_what"], r["last_rel"] = _last_parts(g, now) if g else (None, None)
        # Without movement in the window: when last (date per timefmt, never ISO).
        r["last_quiet"] = (_("last %(when)s") % {"when": when_short(r["last_change"], now)}
                           if r["last_change"] else _("no activity yet"))
        c = task_counts.get(r["id"]) if r["id"] else None
        r["task_segbar"] = _task_segbar(c) if c else None
        r["task_line"] = _task_line(c) if c else None
    return rows


def _props(r) -> dict:
    p = r["properties"]
    return p if isinstance(p, dict) else json.loads(p or "{}")


# S5-F: Kanonisches Board-Vokabular (pm-agent v1.0.0). Reihenfolge = Anzeige.
BOARD_STATES = ("blocked", "in_progress", "open", "done", "closed")
# Board column titles; English keys, translated on use (task 06b09311).
STATE_LABEL = {
    "blocked": N_("Blocked"), "in_progress": N_("In progress"), "open": N_("To do"),
    "done": N_("Done · awaiting review"), "closed": N_("Closed"),
    None: N_("No status"),
}
# Legacy vocabulary (GTD/teambuddy era) → canonical state. Read mapping only.
_BUCKET_STATE = {"done": "done", "doing": "in_progress", "next": "open",
                 "backlog": "open", "later": "open", "waiting": "open"}
# Priority rank across both vocabularies; the display shows the raw value.
_PRIO_RANK = {"urgent": 0, "P1": 0, "high": 1, "P2": 1, "medium": 2, "P3": 2, "low": 3}


def task_state(p: dict) -> str | None:
    """Canonical board state from free task properties (spec S5-F §3).

    Precedence status > status_label > task_status > bucket; a set but
    unknown value yields None ("Ohne Status") — no fall-through, no guessing.
    Properties are free agent JSON (the contract only warns, does not reject) —
    a non-str value (list/dict) is likewise "unknown" and stops the
    fall-through instead of crashing with a TypeError at the unhashable dict lookup."""
    for key in ("status", "status_label", "task_status"):
        v = p.get(key)
        if v is not None:
            return v if isinstance(v, str) and v in BOARD_STATES else None
    b = p.get("bucket")
    return _BUCKET_STATE.get(b) if isinstance(b, str) else None


def prio_rank(p: dict) -> int:
    """Priority rank from both vocabularies: 0 (P1/urgent) to 4 (unset).

    Non-str values (free agent JSON) count as unset instead of raising TypeError
    at the dict lookup."""
    v = p.get("priority")
    return _PRIO_RANK.get(v, 4) if isinstance(v, str) else 4


def board_columns(tasks: list[dict]) -> list[dict]:
    """Tasks → columns for the board page (S5-G): the four active states
    ALWAYS appear — an empty column is visible structure, not an error.
    Abgeschlossen/Ohne Status only when populated (archive or data gap).

    Sorting within the column: prio_rank, stable — the updated_at-desc order
    of the input is kept as a secondary criterion."""
    by_state: dict[str | None, list[dict]] = {}
    for t in tasks:
        by_state.setdefault(t["state"], []).append(t)
    cols: list[dict] = []
    for s in (*_SEG_ORDER, "closed", None):
        entries = by_state.get(s, [])
        if not entries and s not in _SEG_ORDER:
            continue
        entries.sort(key=lambda t: t["prio_rank"])
        cols.append({"state": s or "none", "label": _(STATE_LABEL[s]),
                     "count": len(entries), "entries": entries})
    return cols


# S5-F task 3: list segbar on project cards — active states only, alert links.
_SEG_ORDER = ("blocked", "in_progress", "open", "done")
_STATE_SHORT = {"blocked": N_("blocked"), "in_progress": N_("in progress"),
                "open": N_("open"), "done": N_("done")}


async def _task_counts(conn) -> dict[str, dict[str, int]]:
    """Board state count per project id (active tasks on an active part_of edge)."""
    rows = await conn.fetch(
        """SELECT e.dst_id::text AS project_id, n.properties
           FROM edges e JOIN nodes n ON n.id = e.src_id
           WHERE e.valid_to IS NULL AND e.label = 'part_of'
             AND n.kind = 'task' AND n.status = 'active'""")
    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        s = task_state(_props(r))
        if s in _SEG_ORDER:
            c = counts.setdefault(r["project_id"], {})
            c[s] = c.get(s, 0) + 1
    return counts


def _task_segbar(c: dict[str, int]) -> list[dict]:
    """Segment bars from counters: state + CSS width class per segment."""
    total = sum(c.values())
    return [{"state": s, "w_class": f"w-{pct_step(c[s], total)}"}
            for s in _SEG_ORDER if c.get(s)]


def _task_line(c: dict[str, int]) -> str:
    """„1 blocked · 2 in progress · 3 open · 1 done", in the UI language."""
    return " · ".join(f"{c[s]} {_(_STATE_SHORT[s])}" for s in _SEG_ORDER if c.get(s))


async def project_detail(conn, project_id: str) -> dict | None:
    node = await conn.fetchrow(
        "SELECT id, kind, title, body, context, properties, updated_at "
        "FROM nodes WHERE id = $1::uuid AND status = 'active'", project_id)
    if node is None or node["kind"] != "project":
        return None
    pid = str(node["id"])
    member_rows = await conn.fetch(
        """SELECT n.id, n.title, n.kind, n.status, n.properties, n.updated_at
           FROM edges e JOIN nodes n ON n.id = e.src_id
           WHERE e.valid_to IS NULL AND e.label = 'part_of'
             AND e.dst_id = $1::uuid AND n.status = 'active'
           ORDER BY n.updated_at DESC""", project_id)
    members = [r for r in member_rows if not is_secret_kind(r["kind"])]

    tasks, groups = [], {}
    for r in members:
        if r["kind"] == "task":
            p = _props(r)
            tasks.append({"id": str(r["id"]), "title": r["title"],
                          "state": task_state(p), "prio_rank": prio_rank(p),
                          "priority": p.get("priority"), "effort": p.get("effort"),
                          "category": p.get("category"),
                          "reopen_count": p.get("reopen_count") or 0,
                          "is_milestone": bool(p.get("is_milestone"))})
        elif r["kind"] == "commit":
            # Task 8: commits are counters in the header + push lines in the history —
            # not a content group (otherwise list noise on every push).
            continue
        else:
            groups.setdefault(r["kind"], []).append(
                {"id": str(r["id"]), "title": r["title"], "status": r["status"]})

    clusters = await project_clusters(conn)
    row = next((c for c in clusters if c["id"] == pid), None)
    now = await conn.fetchval("SELECT now()")
    conn_status = await github_app.project_connection_status(conn)
    status = conn_status.get(pid, "no_repo")
    app = await github_app.get_app(conn)
    props = _props(node)
    repo = github_app.normalize_repo(props.get("github_repo"))
    lp = await github_app.latest_push(conn, pid)
    if lp is not None:
        lp = {**lp, "line": push_line(lp, now)}
    # install_url only in the two states in which the admin can act:
    # install the app (deep link) or create the app (integrations page).
    if status == "not_installed":
        install_url = app["install_url"] if app else None
    elif status == "app_missing":
        install_url = "/integrations/github"
    else:
        install_url = None
    badge = conn_badge(status, owner=github_app.repo_owner(repo) if repo else None,
                       install_url=install_url if status == "not_installed" else None,
                       stale_days=_stale_days(lp["received_at"], now) if lp else None)
    commit_count = (await github_app.commit_counts(conn)).get(pid, 0)
    # Summary line of the detail page: same counting/display logic as the
    # project list (active states only) — one source, one vocabulary.
    active = {s: n for s in _SEG_ORDER
              if (n := sum(1 for t in tasks if t["state"] == s))}
    return {
        "id": pid, "title": node["title"], "context": node["context"],
        "body": node["body"], "updated_at": node["updated_at"],
        "freshness": freshness(row["last_change"] if row else None, now),
        "last_change": row["last_change"] if row else None,
        "conn_status": status,
        "conn_label": status_text(status),
        "conn_badge": badge,
        "install_url": install_url,
        "latest_push": lp,
        "commit_count": commit_count,
        "entity_count": row["entity_count"] if row else 0,
        "edge_count": row["edge_count"] if row else 0,
        "kind_groups": [{"kind": k, "slug": kind_slug(k), "entries": v}
                        for k, v in sorted(groups.items())],
        "board_cols": board_columns(tasks),
        "task_total": len(tasks),
        "task_segbar": _task_segbar(active) if active else None,
        "task_line": _task_line(active) if active else None,
        "github_repo": props.get("github_repo"),
    }
