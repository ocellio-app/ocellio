"""GitHub App — part 2: push rows, project status, repo overview, repo assignment.

Complements `integrations/github_app.py` (part 1: manifest, conversion, app store,
installations) with the read/write functions over `github_pushes`, the
status derivation (spec §3: seven states) and the ONLY
core write of the GitHub path (`set_project_repo`, function-local import — the
web layer imports github_app but must never see `ocellio.core`).

The contract path stays `ocellio.integrations.github_app` (re-export there, at the top
of the file). This module imports github_app only function-locally,
so that no import cycle arises — no matter which of the two modules loads first.
STATUSES/STATUS_LABEL stay in part 1 (single source).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

import asyncpg

from ocellio.settings import settings

if TYPE_CHECKING:  # pragma: no cover — for the signature only, no runtime import
    from ocellio.ingest.adapters.github import PushMeta

_log = logging.getLogger("ocellio.integrations.github_app_status")

# Repo state of the admin overview (project_repos_overview), NOT a project status:
# hence its own constant instead of an entry in STATUS_LABEL (part 1).
REPO_UNASSIGNED_LABEL = "No project assigned"

MAX_COMMITS = 50                 # spec §5: commits jsonb max 50 entries
UNASSIGNED_RETENTION_DAYS = 7    # spec §6.3 no. 3: unassigned rows > 7 days are dropped

_PUSH_COLS = ("id, delivery_id, project_id, repo, ref, branch, is_default_branch, "
              "before_sha, after_sha, compare_url, pusher, forced, commit_count, "
              "commits, received_at")


def props_as_dict(val) -> dict:
    """asyncpg returns jsonb as str without a codec — normalize."""
    if isinstance(val, dict):
        return val
    return json.loads(val or "{}")


def _as_list(val) -> list:
    if isinstance(val, list):
        return val
    return json.loads(val or "[]")


# ---------------------------------------------------------------------------
# Push rows (github_pushes) — one push = one row per matched project
# ---------------------------------------------------------------------------

async def record_push(conn: asyncpg.Connection, *, delivery_id: str,
                      project_id: str | None, meta: PushMeta,
                      commits: list[dict]) -> bool:
    """One github_pushes row per (delivery, project). `commits` is in GitHub's
    delivery order (oldest first) and is capped to the NEWEST
    MAX_COMMITS — the head commit is the most visible line in the
    project header and must not disappear even on a force push of more than 50
    commits; `commit_count` counts all. Redelivery → False (ON CONFLICT DO
    NOTHING via the UNIQUE NULLS NOT DISTINCT constraint, also applies to
    project_id NULL). Beforehand it cleans up unassigned rows older than
    UNASSIGNED_RETENTION_DAYS; assigned rows stay (spec §10)."""
    await conn.execute(
        "DELETE FROM github_pushes WHERE project_id IS NULL "
        "AND received_at < now() - make_interval(days => $1)",
        UNASSIGNED_RETENTION_DAYS)
    row = await conn.fetchrow(
        """INSERT INTO github_pushes
             (delivery_id, project_id, repo, ref, branch, is_default_branch,
              before_sha, after_sha, compare_url, pusher, forced, commit_count, commits)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb)
           ON CONFLICT DO NOTHING
           RETURNING id""",
        delivery_id, project_id, meta.repo, meta.ref, meta.branch,
        bool(meta.is_default_branch), meta.before or None, meta.after or None,
        meta.compare or None, meta.pusher or None, bool(meta.forced),
        len(commits), json.dumps(commits[-MAX_COMMITS:]))
    return row is not None


async def unassigned_pushes(conn: asyncpg.Connection, *,
                            days: int = UNASSIGNED_RETENTION_DAYS) -> list[dict]:
    """Unassigned pushes (project_id NULL) of the last `days` days, condensed per
    repo: {repo, count, last_at, branches} — most recent repo first.
    Admin page only ("Unassigned"), never in the pulse."""
    rows = await conn.fetch(
        """SELECT repo, count(*) AS count, max(received_at) AS last_at,
                  array_agg(DISTINCT branch ORDER BY branch) AS branches
             FROM github_pushes
            WHERE project_id IS NULL
              AND received_at >= now() - make_interval(days => $1)
            GROUP BY repo
            ORDER BY max(received_at) DESC, repo""",
        days)
    return [{"repo": r["repo"], "count": int(r["count"]), "last_at": r["last_at"],
             "branches": list(r["branches"])} for r in rows]


async def assign_unassigned_pushes(conn: asyncpg.Connection, *, repo: str,
                                   project_id: str) -> int:
    """Attaches all unassigned rows of a repo (case-insensitive) to a
    project. Skips deliveries for which the project already has a row
    (UNIQUE protection). Returns the number of reassigned rows."""
    res = await conn.execute(
        """UPDATE github_pushes p SET project_id = $2::uuid
            WHERE p.project_id IS NULL AND lower(p.repo) = lower($1)
              AND NOT EXISTS (SELECT 1 FROM github_pushes q
                               WHERE q.delivery_id = p.delivery_id
                                 AND q.project_id = $2::uuid)""",
        repo, project_id)
    return int(res.rsplit(" ", 1)[-1])


async def latest_push(conn: asyncpg.Connection, project_id: str) -> dict | None:
    """Most recent push row of a project for the status line in the project header;
    head_title = title of the row's last commit (GitHub delivers the head
    last, record_push keeps it even when capping)."""
    r = await conn.fetchrow(
        """SELECT received_at, branch, commit_count, compare_url, forced, commits
             FROM github_pushes
            WHERE project_id = $1::uuid
            ORDER BY received_at DESC, id DESC
            LIMIT 1""",
        project_id)
    if r is None:
        return None
    commits = _as_list(r["commits"])
    head_title = (commits[-1].get("title") or "") if commits else ""
    return {"received_at": r["received_at"], "branch": r["branch"],
            "commit_count": r["commit_count"], "head_title": head_title,
            "compare_url": r["compare_url"], "forced": r["forced"]}


async def recent_pushes(conn: asyncpg.Connection, *, days: int) -> list[dict]:
    """Assigned push rows (project_id IS NOT NULL) in the `days` window,
    most recent first. Fields like the table; project_id as str, commits as
    list — input for pulse_data.push_events (task 7)."""
    rows = await conn.fetch(
        f"""SELECT {_PUSH_COLS} FROM github_pushes
             WHERE project_id IS NOT NULL
               AND received_at >= now() - make_interval(days => $1)
             ORDER BY received_at DESC, id DESC""",
        days)
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        d["project_id"] = str(d["project_id"])
        d["commits"] = _as_list(d["commits"])
        out.append(d)
    return out


async def commit_counts(conn: asyncpg.Connection) -> dict[str, int]:
    """project_id → number of active commit nodes with a valid part_of edge to
    an active project (counter "n commits" in the project header, task 8)."""
    rows = await conn.fetch(
        """SELECT e.dst_id AS project_id, count(DISTINCT n.id) AS n
             FROM edges e
             JOIN nodes n ON n.id = e.src_id
             JOIN nodes p ON p.id = e.dst_id
            WHERE e.label = 'part_of' AND e.valid_to IS NULL
              AND n.kind = 'commit' AND n.status = 'active'
              AND p.kind = 'project' AND p.status = 'active'
            GROUP BY e.dst_id""")
    return {str(r["project_id"]): int(r["n"]) for r in rows}


# ---------------------------------------------------------------------------
# Projektstatus (Spec §3) — abgeleitet, nie gespeichert
# ---------------------------------------------------------------------------

async def _app_exists(conn: asyncpg.Connection) -> bool:
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM github_app WHERE id = 1)"))


async def _active_projects(conn: asyncpg.Connection) -> list[dict]:
    """Active project nodes with normalized repo: {id, title, repo|None}.
    Own query instead of github_app._project_repos: the status must map EVERY active
    project, including those without github_repo (→ no_repo). Sorted by title
    — with multiple assignment the first project is the representative in the
    overview."""
    from ocellio.integrations.github_app import normalize_repo
    rows = await conn.fetch(
        "SELECT id, title, properties FROM nodes "
        "WHERE status='active' AND kind='project' ORDER BY title, id")
    return [{"id": str(r["id"]), "title": r["title"],
             "repo": normalize_repo(props_as_dict(r["properties"]).get("github_repo"))}
            for r in rows]


async def project_connection_status(conn: asyncpg.Connection) -> dict[str, str]:
    """project_id → STATUSES. With app: no_repo → not_installed (owner without an
    active installation) → repo_not_selected (installation 'selected', repo not
    granted) → installed_no_push → connected (push < webhook_stale_days) →
    connected_stale. Without app: app_missing (repo set) or no_repo. Owner/repo are
    compared case-insensitively (GitHub semantics). Read-only, no core import."""
    from ocellio.integrations.github_app import repo_owner
    projects = await _active_projects(conn)
    if not await _app_exists(conn):
        return {p["id"]: ("app_missing" if p["repo"] else "no_repo") for p in projects}
    inst = await conn.fetch(
        "SELECT lower(account_login) AS owner, repository_selection "
        "FROM github_installations WHERE deleted_at IS NULL AND suspended_at IS NULL")
    selection: dict[str, str] = {}
    for r in inst:  # multiple installations per owner: 'all' wins
        prev = selection.get(r["owner"])
        selection[r["owner"]] = (
            "all" if "all" in (prev, r["repository_selection"]) else "selected")
    known = {r["repo"] for r in await conn.fetch(
        "SELECT lower(r.full_name) AS repo FROM github_repos r "
        "JOIN github_installations i ON i.installation_id = r.installation_id "
        "WHERE r.removed_at IS NULL AND i.deleted_at IS NULL AND i.suspended_at IS NULL")}
    pushes = await conn.fetch(
        "SELECT project_id, "
        "       max(received_at) >= now() - make_interval(days => $1) AS fresh "
        "FROM github_pushes WHERE project_id IS NOT NULL GROUP BY project_id",
        settings.webhook_stale_days)
    fresh = {str(r["project_id"]): bool(r["fresh"]) for r in pushes}
    out: dict[str, str] = {}
    for p in projects:
        repo = p["repo"]
        if not repo:
            out[p["id"]] = "no_repo"
            continue
        owner = repo_owner(repo).lower()
        if owner not in selection:
            out[p["id"]] = "not_installed"
        elif selection[owner] == "selected" and repo.lower() not in known:
            out[p["id"]] = "repo_not_selected"
        elif p["id"] not in fresh:
            out[p["id"]] = "installed_no_push"
        elif fresh[p["id"]]:
            out[p["id"]] = "connected"
        else:
            out[p["id"]] = "connected_stale"
    return out


async def project_repos_overview(conn: asyncpg.Connection) -> list[dict]:
    """One row per repo from github_repos (not removed) ∪ project.github_repo (active
    projects): {repo, project_id|None, project_title|None, status,
    last_push_at, multi}. `status` = project status of the first assigned
    project, otherwise "unassigned" (label: REPO_UNASSIGNED_LABEL — not a
    project status, hence not in STATUS_LABEL); `multi` = more than one active
    project on the same repo (admin page warns). last_push_at =
    max(github_repos.last_push_at, most recent github_pushes row) — also covers
    legacy-route pushes. Sorted by repo (case-insensitive)."""
    projects = await _active_projects(conn)
    status = await project_connection_status(conn)
    repo_rows = await conn.fetch(
        "SELECT full_name, last_push_at FROM github_repos WHERE removed_at IS NULL")
    push_rows = await conn.fetch(
        "SELECT lower(repo) AS repo, max(received_at) AS last_at "
        "FROM github_pushes GROUP BY lower(repo)")
    names: dict[str, str] = {}              # lower → Anzeige-Schreibweise
    last: dict[str, datetime | None] = {}
    for r in repo_rows:
        key = r["full_name"].lower()
        names.setdefault(key, r["full_name"])
        last[key] = r["last_push_at"]
    for r in push_rows:
        prev = last.get(r["repo"])
        if prev is None or r["last_at"] > prev:
            last[r["repo"]] = r["last_at"]
    by_repo: dict[str, list[dict]] = {}
    for p in projects:
        if p["repo"]:
            key = p["repo"].lower()
            names.setdefault(key, p["repo"])
            by_repo.setdefault(key, []).append(p)
    out: list[dict] = []
    for key in sorted(names):
        ps = by_repo.get(key, [])
        first = ps[0] if ps else None
        out.append({
            "repo": names[key],
            "project_id": first["id"] if first else None,
            "project_title": first["title"] if first else None,
            "status": status.get(first["id"], "no_repo") if first else "unassigned",
            "last_push_at": last.get(key),
            "multi": len(ps) > 1,
        })
    return out


# ---------------------------------------------------------------------------
# The only core write of the GitHub path (spec §2: github_repo = single source of truth)
# ---------------------------------------------------------------------------

async def set_project_repo(pool: asyncpg.Pool, project_id: str, repo: str | None,
                           *, actor: str) -> bool:
    """Sets (or removes, repo=None) properties.github_repo on the active
    project node — event-sourced via core.update_node, expected_version freshly
    read, actor = caller (token actor / admin / legacy webhook). The core import
    is function-local: the web layer imports github_app but must never
    see ocellio.core (guard tests/web/test_mount.py). Normalizes `repo`
    ('owner/name'); unchanged value → True without an event (idempotent).
    False on an unparsable project_id, unparsable repo, unknown/inactive
    project or a domain error of the write (logged) — a repo stamp
    never blocks a delivery. Everything else fails loudly."""
    from uuid import UUID

    from ocellio.core.nodes import update_node
    from ocellio.domain.errors import InvalidOperation, NotFound, VersionConflict
    from ocellio.domain.events import UpdateNode
    from ocellio.integrations.github_app import normalize_repo

    try:
        pid = UUID(project_id)
    except ValueError:
        return False
    if repo is not None:
        repo = normalize_repo(repo)
        if repo is None:
            return False
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT version, properties FROM nodes "
            "WHERE id=$1::uuid AND status='active' AND kind='project'",
            pid)
    if row is None:
        return False
    props = props_as_dict(row["properties"])
    if repo is None:
        if "github_repo" not in props:
            return True
    elif props.get("github_repo") == repo:
        return True
    new_props = {k: v for k, v in props.items() if k != "github_repo"}
    if repo is not None:
        new_props["github_repo"] = repo
    try:
        await update_node(
            pool,
            UpdateNode(id=pid, expected_version=row["version"],
                       properties=new_props),
            actor=actor)
    except (NotFound, VersionConflict, InvalidOperation) as exc:
        _log.warning("set_project_repo failed for %s: %s", project_id, exc)
        return False
    return True
