"""
ocellio.mcp.tools.github — connect_repo (GitHub App, agent-first; Spec §6.4).

Scope enforcement:
- require_write; a kind scope without 'project' → the not_found of a
  missing project, before any lookup (task 16950805, no existence oracle);
  fetch project (active AND kind='project', else not_found)
  → check_context(project.context).
- The ONLY graph write is github_app.set_project_repo (event-sourced
  update_node, actor = token actor). No GitHub API call, no secret in reach.
- repo=None → status query only (no write).

Tool description and next_step are English: ocellio talks to agents in English
only (owner 2026-11-27, task 06b09311).
"""
from __future__ import annotations

import uuid as _uuid

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.embed.client import Embedder
from ocellio.integrations import github_app
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    kind_in_scope,
    make_error_result,
    require_write,
)
from ocellio.mcp.server import _resolve_auth_from_ctx

_INSTALLATIONS_URL = "https://github.com/settings/installations"
_ADMIN_PAGE = "/integrations/github"

CONVENTION = (
    "Commit trailer `Refs: {short_id}` (a comma list is allowed, as are a full UUID "
    "or an entity URL) links the commit to an entity of this project; "
    "short id = last 8 hex chars of the entity UUID, resolved only against members "
    "of the project."
)


def short_id(entity_id: str) -> str:
    """Short id = last 8 hex chars of the UUID (without hyphens)."""
    return _uuid.UUID(str(entity_id)).hex[-8:]


def next_step(status: str, *, repo: str | None, owner: str | None,
              install_url: str | None, short: str) -> str:
    """Next action for the agent per status (STATUSES from github_app), in English."""
    if status == "no_repo":
        return "No repository connected. Call connect_repo(project_id, 'owner/name')."
    if status == "app_missing":
        return ("The GitHub App is missing. An admin creates it once at "
                f"{_ADMIN_PAGE}; then call connect_repo again.")
    if status == "not_installed":
        return (f"The GitHub App is not installed for {owner} yet. An owner of {owner} "
                f"installs it here: {install_url or _ADMIN_PAGE}")
    if status == "repo_not_selected":
        return (f"The installation for {owner} is limited to selected repositories. "
                f"Add {repo} there: {_INSTALLATIONS_URL}")
    if status == "installed_no_push":
        return (f"Connected, waiting for the first push. Push commits with the trailer "
                f"`Refs: {short}`.")
    if status == "connected":
        return (f"Connected, pushes arrive. Commits with the trailer `Refs: {short}` "
                "link them to entities of this project.")
    if status == "connected_stale":
        return ("Connected, but no push for a long time. Check the webhook deliveries "
                "on GitHub (repository → Settings → Webhooks).")
    return f"Status unknown. Check {_ADMIN_PAGE}."


async def _fetch_project(conn: asyncpg.Connection, project_id: str) -> dict | None:
    row = await conn.fetchrow(
        "SELECT context, properties FROM nodes "
        "WHERE id = $1::uuid AND status = 'active' AND kind = 'project'",
        project_id,
    )
    return dict(row) if row else None


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "Connect a GitHub repository to a project, or query the connection status. "
        "Sets properties.github_repo on the project node (event-sourced, actor = token). "
        "repo accepts 'owner/name' or a GitHub URL; omit repo to only read the status. "
        "Returns status, an English next_step, install_url (when the GitHub App exists), "
        "the project's short_id and the commit convention: reference entities with the "
        "trailer `Refs: <short_id>` (short_id = last 8 hex chars of the entity UUID; "
        "comma lists, full UUIDs and entity URLs also work)."
    ))
    async def connect_repo(
        project_id: str,
        ctx: Context,
        repo: str | None = None,
    ) -> dict:
        """
        Connect a repo to a project or read its connection status.

        Args:
            project_id: UUID of an active project node (required).
            repo:       'owner/name' or GitHub URL. Omit for a status-only call.
        """
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))

        scope = auth.scope
        try:
            require_write(scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        # Malformed id → same not_found envelope as a missing node (leak-free,
        # and no asyncpg DataError from the ::uuid cast).
        try:
            pid = str(_uuid.UUID(str(project_id)))
        except (ValueError, TypeError, AttributeError):
            return make_error_result("not_found", f"project {project_id} not found")

        # Task 16950805: a token whose kind scope lacks 'project' can neither
        # read a project (get_entity: not_found) nor connect one, so it gets
        # the not_found of an unknown id. The check depends on the scope alone
        # and therefore runs BEFORE the lookup: after it, the context check
        # below would answer permission_denied (naming the context) for an
        # active project in a foreign context and confirm that id.
        if not kind_in_scope(scope, "project"):
            return make_error_result("not_found", f"project {pid} not found")

        async with pool.acquire() as conn:
            project = await _fetch_project(conn, pid)
        if project is None:
            return make_error_result("not_found", f"project {pid} not found")

        # Task 06abbce9: a project in a foreign context answers like an
        # unknown id; permission_denied would name its context.
        try:
            check_context(scope, project["context"])
        except McpPermissionError:
            return make_error_result("not_found", f"project {pid} not found")

        props = github_app.props_as_dict(project["properties"])
        current = github_app.normalize_repo(props.get("github_repo"))
        target = current
        if repo is not None:
            target = github_app.normalize_repo(repo)
            if target is None:
                return make_error_result(
                    "invalid_argument",
                    f"repo {repo!r} is not a GitHub repository — pass 'owner/name' "
                    "or a github.com URL")
            # Event-sourced update_node with a freshly read expected_version;
            # True on success AND on no-op (same repo already set).
            ok = await github_app.set_project_repo(pool, pid, target, actor=auth.actor_id)
            if not ok:
                return make_error_result(
                    "internal_error", f"could not set github_repo on project {pid}")

        async with pool.acquire() as conn:
            statuses = await github_app.project_connection_status(conn)
            app = await github_app.get_app(conn)
        status = statuses.get(pid, "no_repo")
        install = app["install_url"] if app else None
        owner = github_app.repo_owner(target) if target else None
        short = short_id(pid)
        return {
            "project_id": pid,
            "repo": target,
            "status": status,
            "status_label": github_app.STATUS_LABEL.get(status, status),
            "next_step": next_step(status, repo=target, owner=owner,
                                   install_url=install, short=short),
            "install_url": install,
            "short_id": short,
            "convention": CONVENTION.format(short_id=short),
        }
