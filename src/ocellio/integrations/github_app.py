"""GitHub App integration (Spec 2026-09-09, Phase 1): Manifest-Flow, Conversion,
App-Store, installations, repos, owner checklist. Part 2 (task 4) adds
status, overview, push rows and set_project_repo.

One app per ocellio instance (github_app, id = 1). The only secret is the app's
webhook secret (Fernet, OCELLIO_WEBHOOK_ENC_KEY). PEM and client_secret
from the manifest conversion are discarded: ocellio calls no GitHub API in
operation and never writes to GitHub. Pure asyncpg layer plus httpx
for the one-time conversion — no FastAPI, no ocellio.core import at
module level (the web layer may import this module)."""
from __future__ import annotations

import logging
import re
from urllib.parse import quote, urlparse

import asyncpg
import httpx

from ocellio import crypto

# Part 2 (push rows, status, overview, set_project_repo) lives in
# github_app_status.py (700-line rule). Redundant alias = explicit re-export
# (ruff F401-free); the contract path for all callers stays THIS module.
from ocellio.integrations.github_app_status import (
    MAX_COMMITS as MAX_COMMITS,
    REPO_UNASSIGNED_LABEL as REPO_UNASSIGNED_LABEL,
    UNASSIGNED_RETENTION_DAYS as UNASSIGNED_RETENTION_DAYS,
    assign_unassigned_pushes as assign_unassigned_pushes,
    commit_counts as commit_counts,
    latest_push as latest_push,
    project_connection_status as project_connection_status,
    project_repos_overview as project_repos_overview,
    props_as_dict as props_as_dict,
    recent_pushes as recent_pushes,
    record_push as record_push,
    set_project_repo as set_project_repo,
    unassigned_pushes as unassigned_pushes,
)

_log = logging.getLogger("ocellio.integrations.github_app")

_API = "https://api.github.com"
_TIMEOUT = 10.0
_ACCEPT = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
# GitHub rejects the manifest with "name is too long (maximum is 34 characters)";
# the host part can get long, so truncate hard.
_APP_NAME_MAX = 34

STATUSES = ("no_repo", "app_missing", "not_installed", "repo_not_selected",
            "installed_no_push", "connected", "connected_stale")

# Badge texts (project pages, MCP status_label). Dynamic additions
# (owner, "for N days") are built by the web layer itself; "" = no badge.
STATUS_LABEL: dict[str, str] = {
    "no_repo": "",
    "app_missing": "GitHub app missing",
    "not_installed": "Install the GitHub app",
    "repo_not_selected": "Allow the repo on GitHub",
    "installed_no_push": "GitHub ✓ · waiting for the first push",
    "connected": "GitHub ✓",
    "connected_stale": "GitHub ⚠ quiet",
}


class GitHubAppError(Exception):
    """Manifest/conversion error with a stable code for the (German) flash messages:
    enc_key_missing | state_mismatch | code_expired | network_error | crypto_error
    | conversion_invalid."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Repo normalization (moved here from web/webhooks._normalize_repo)
# ---------------------------------------------------------------------------

_GH_HTTP_RE = re.compile(r"^(https?://)?(www\.)?github\.com/", re.I)
_GH_SSH_RE = re.compile(r"^git@github\.com:", re.I)
_GIT_SUFFIX_RE = re.compile(r"\.git/?$")
_WS_RE = re.compile(r"\s")


def normalize_repo(value: str | None) -> str | None:
    """'owner/name' from 'owner/name', '[https://]github.com/owner/name[.git][/…]',
    'git@github.com:owner/name.git' or with whitespace/slashes around it;
    None if not parsable. Whitespace inside owner/name → None
    (CHECK constraint on github_repos.full_name)."""
    if not value:
        return None
    s = _GH_HTTP_RE.sub("", value.strip())
    s = _GH_SSH_RE.sub("", s)
    s = _GIT_SUFFIX_RE.sub("", s).strip("/")
    parts = s.split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    if _WS_RE.search(parts[0]) or _WS_RE.search(parts[1]):
        return None
    return f"{parts[0]}/{parts[1]}"


def repo_owner(repo: str) -> str:
    """Owner part of a normalized 'owner/name'."""
    return repo.split("/", 1)[0]


def install_url(slug: str) -> str:
    """Installation deep link of the app (owner checklist, badges, connect_repo)."""
    return f"https://github.com/apps/{quote(slug, safe='')}/installations/new"


# ---------------------------------------------------------------------------
# Manifest (spec §6.1) — all URLs derive from the given origin (settings.rp_origin)
# ---------------------------------------------------------------------------

def build_manifest(origin: str) -> dict:
    """Manifest JSON for the form POST to https://github.com/settings/apps/new.
    public=true (installation on multiple owners), only push + contents/metadata read."""
    base = origin.rstrip("/")
    host = urlparse(base).netloc or base
    return {
        "name": f"ocellio ({host})"[:_APP_NAME_MAX],
        "url": base,
        "hook_attributes": {"url": f"{base}/hooks/github", "active": True},
        "redirect_url": f"{base}/integrations/github/callback",
        "setup_url": f"{base}/integrations/github",
        "setup_on_update": True,
        "public": True,
        "default_events": ["push"],
        "default_permissions": {"contents": "read", "metadata": "read"},
        "request_oauth_on_install": False,
    }


# ---------------------------------------------------------------------------
# Manifest conversion (one-time, no auth; code valid for 1 h)
# ---------------------------------------------------------------------------

async def convert_manifest(code: str) -> dict:
    """POST /app-manifests/{code}/conversions → {app_id, slug, name, html_url,
    owner_login, webhook_secret}. PEM and client_secret are discarded here.
    Raises GitHubAppError: code_expired (404) | network_error (transport) |
    conversion_invalid (other status, no JSON, required fields missing)."""
    if not code:
        raise GitHubAppError("conversion_invalid", "empty code")
    url = f"{_API}/app-manifests/{quote(code, safe='')}/conversions"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(url, headers=_ACCEPT)
    except httpx.HTTPError as exc:
        _log.warning("github app manifest conversion failed (network)", exc_info=True)
        raise GitHubAppError("network_error") from exc
    if r.status_code == 404:
        raise GitHubAppError("code_expired")
    if r.status_code != 201:
        raise GitHubAppError("conversion_invalid", f"http_{r.status_code}")
    try:
        body = r.json()
        if not isinstance(body, dict):
            raise GitHubAppError("conversion_invalid", "no object")
        app_id, slug, secret = body.get("id"), body.get("slug"), body.get("webhook_secret")
        if not isinstance(app_id, int) or not slug or not secret:
            raise GitHubAppError("conversion_invalid", "missing id/slug/webhook_secret")
        owner = body.get("owner") if isinstance(body.get("owner"), dict) else {}
        return {
            "app_id": app_id,
            "slug": str(slug),
            "name": str(body.get("name") or slug),
            "html_url": str(body.get("html_url") or f"https://github.com/apps/{slug}"),
            "owner_login": owner.get("login"),
            "webhook_secret": str(secret),
        }
    except (ValueError, KeyError, TypeError) as exc:
        # No JSON or unexpected shape of the body; GitHubAppError (not a subtype
        # of these three) deliberately falls through, everything else fails loudly.
        raise GitHubAppError("conversion_invalid", "unreadable body") from exc


# ---------------------------------------------------------------------------
# App store (github_app, exactly one row id = 1)
# ---------------------------------------------------------------------------

async def store_app(conn: asyncpg.Connection, *, app_id: int, slug: str, name: str,
                    html_url: str, owner_login: str | None, webhook_secret: str,
                    created_by: str | None) -> None:
    """Stores the app after the conversion; replaces an existing row
    (new app → ping_received_at back to NULL, created_at stays the first creation).
    Raises crypto.WebhookCryptoError if the ENC key is missing/invalid — then
    nothing is written. id is set explicitly: the column has no DEFAULT."""
    enc = crypto.encrypt(webhook_secret)
    await conn.execute(
        """INSERT INTO github_app (id, app_id, slug, name, html_url, owner_login,
                                   webhook_secret_enc, ping_received_at, created_by)
           VALUES (1, $1, $2, $3, $4, $5, $6, NULL, $7::uuid)
           ON CONFLICT (id) DO UPDATE
             SET app_id = EXCLUDED.app_id, slug = EXCLUDED.slug, name = EXCLUDED.name,
                 html_url = EXCLUDED.html_url, owner_login = EXCLUDED.owner_login,
                 webhook_secret_enc = EXCLUDED.webhook_secret_enc,
                 ping_received_at = NULL, created_by = EXCLUDED.created_by,
                 updated_at = now()""",
        int(app_id), slug, name, html_url, owner_login, enc, created_by)


async def get_app(conn: asyncpg.Connection) -> dict | None:
    """Public app metadata for UI/MCP — never the secret. secret_ok says
    whether the stored secret can be decrypted with the current ENC key."""
    row = await conn.fetchrow(
        "SELECT app_id, slug, name, html_url, owner_login, webhook_secret_enc, "
        "ping_received_at, created_at FROM github_app WHERE id = 1")
    if row is None:
        return None
    try:
        crypto.decrypt(bytes(row["webhook_secret_enc"]))
        secret_ok = True
    except crypto.WebhookCryptoError:
        secret_ok = False
    return {
        "app_id": int(row["app_id"]),
        "slug": row["slug"],
        "name": row["name"],
        "html_url": row["html_url"],
        "owner_login": row["owner_login"],
        "ping_received_at": row["ping_received_at"],
        "created_at": row["created_at"],
        "install_url": install_url(row["slug"]),
        "secret_ok": secret_ok,
    }


async def get_webhook_secret(conn: asyncpg.Connection) -> str | None:
    """Plaintext secret for the HMAC check; None without an app or without a matching key."""
    row = await conn.fetchrow("SELECT webhook_secret_enc FROM github_app WHERE id = 1")
    if row is None:
        return None
    try:
        return crypto.decrypt(bytes(row["webhook_secret_enc"]))
    except crypto.WebhookCryptoError:
        return None


async def set_webhook_secret(conn: asyncpg.Connection, secret: str) -> None:
    """Rotation: store the secret newly generated at GitHub, encrypted. Raises
    crypto.WebhookCryptoError without a valid key. No-op without an app row."""
    await conn.execute(
        "UPDATE github_app SET webhook_secret_enc = $1, updated_at = now() WHERE id = 1",
        crypto.encrypt(secret))


async def clear_app(conn: asyncpg.Connection) -> None:
    """Remove the app including installations and repos; github_pushes stay (history).
    Order: github_repos points to github_installations via FK without ON DELETE."""
    async with conn.transaction():
        await conn.execute("DELETE FROM github_repos")
        await conn.execute("DELETE FROM github_installations")
        await conn.execute("DELETE FROM github_app WHERE id = 1")


async def stamp_ping(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "UPDATE github_app SET ping_received_at = now(), updated_at = now() WHERE id = 1")


# ---------------------------------------------------------------------------
# Installationen & Repos (installation / installation_repositories / push)
# ---------------------------------------------------------------------------

_INSTALLATION_ACTIONS = frozenset(
    {"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"})


def _installation_id(payload: dict) -> int | None:
    inst = payload.get("installation")
    if not isinstance(inst, dict):
        return None
    iid = inst.get("id")
    return iid if isinstance(iid, int) and not isinstance(iid, bool) else None


def _repo_names(items: object) -> list[str]:
    """Normalized full_names of a GitHub repositories[] list, deduplicated."""
    out: list[str] = []
    if not isinstance(items, list):
        return out
    for item in items:
        if isinstance(item, dict):
            name = normalize_repo(item.get("full_name"))
            if name and name not in out:
                out.append(name)
    return out


async def _upsert_repos(conn: asyncpg.Connection, names: list[str],
                        installation_id: int) -> None:
    if not names:
        return
    await conn.execute(
        """INSERT INTO github_repos (full_name, installation_id)
           SELECT unnest($1::text[]), $2::bigint
           ON CONFLICT (full_name) DO UPDATE
             SET installation_id = EXCLUDED.installation_id, removed_at = NULL""",
        names, installation_id)


async def _installation_known(conn: asyncpg.Connection, installation_id: int) -> bool:
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM github_installations WHERE installation_id = $1)",
        installation_id))


async def upsert_installation(conn: asyncpg.Connection, payload: dict) -> bool:
    """`installation` event (created/deleted/suspend/unsuspend/new_permissions_accepted).
    False without installation, for an action outside the allowlist, without an app or on
    app_id mismatch (foreign app) — then nothing is written. deleted →
    deleted_at + repos removed_at; suspend/unsuspend → suspended_at; created →
    both markers back to NULL; repositories[] → github_repos (learning upsert).
    The write phase runs in one transaction: installation and repos of an
    event land together or not at all (the router holds no transaction)."""
    iid = _installation_id(payload)
    action = payload.get("action")
    if iid is None or action not in _INSTALLATION_ACTIONS:
        return False
    inst = payload["installation"]
    app_id = await conn.fetchval("SELECT app_id FROM github_app WHERE id = 1")
    if app_id is None or inst.get("app_id") != app_id:
        return False
    account = inst.get("account") if isinstance(inst.get("account"), dict) else {}
    login = account.get("login")
    if not isinstance(login, str) or not login:
        return False
    selection = inst.get("repository_selection")
    if selection not in ("all", "selected"):
        selection = "selected"
    async with conn.transaction():
        await conn.execute(
            """INSERT INTO github_installations
                 (installation_id, account_login, account_type, repository_selection,
                  suspended_at, deleted_at)
               VALUES ($1, $2, $3, $4,
                       CASE WHEN $5 = 'suspend' THEN now() END,
                       CASE WHEN $5 = 'deleted' THEN now() END)
               ON CONFLICT (installation_id) DO UPDATE
                 SET account_login = EXCLUDED.account_login,
                     account_type = EXCLUDED.account_type,
                     repository_selection = EXCLUDED.repository_selection,
                     suspended_at = CASE WHEN $5 = 'suspend' THEN now()
                                         WHEN $5 IN ('unsuspend', 'created') THEN NULL
                                         ELSE github_installations.suspended_at END,
                     deleted_at = CASE WHEN $5 = 'deleted' THEN now()
                                       WHEN $5 = 'created' THEN NULL
                                       ELSE github_installations.deleted_at END,
                     updated_at = now()""",
            iid, login, account.get("type"), selection, action)
        if action == "deleted":
            await conn.execute(
                "UPDATE github_repos SET removed_at = now() "
                "WHERE installation_id = $1 AND removed_at IS NULL", iid)
        else:
            await _upsert_repos(conn, _repo_names(payload.get("repositories")), iid)
    return True


async def apply_installation_repositories(conn: asyncpg.Connection, payload: dict) -> None:
    """`installation_repositories` event (added/removed). Unknown installation →
    no-op (only installations that passed the app_id check carry repos).
    A re-added repo gets removed_at = NULL, added_at stays. The
    removed branch applies only to repos of THIS installation: a late event of an
    old installation must not remove a repo that now lives elsewhere.
    The write phase runs in one transaction (see upsert_installation)."""
    iid = _installation_id(payload)
    if iid is None or not await _installation_known(conn, iid):
        return
    selection = payload.get("repository_selection")
    async with conn.transaction():
        if selection in ("all", "selected"):
            await conn.execute(
                "UPDATE github_installations SET repository_selection = $2, updated_at = now() "
                "WHERE installation_id = $1", iid, selection)
        await _upsert_repos(conn, _repo_names(payload.get("repositories_added")), iid)
        removed = _repo_names(payload.get("repositories_removed"))
        if removed:
            await conn.execute(
                "UPDATE github_repos SET removed_at = now() "
                "WHERE full_name = ANY($1::text[]) AND installation_id = $2 "
                "  AND removed_at IS NULL", removed, iid)


async def installation_active(conn: asyncpg.Connection, installation_id: int) -> bool:
    """True if the installation is known, not deleted and not suspended."""
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM github_installations "
        " WHERE installation_id = $1 AND deleted_at IS NULL AND suspended_at IS NULL)",
        installation_id))


async def touch_repo(conn: asyncpg.Connection, *, full_name: str, installation_id: int,
                     ref: str) -> None:
    """Learning upsert on push: assign repo to the installation, set last_push_at/_ref,
    reset removed_at (a push proves membership); added_at stays.
    No-op for an unparsable name or unknown installation (FK)."""
    repo = normalize_repo(full_name)
    if repo is None or not await _installation_known(conn, installation_id):
        return
    await conn.execute(
        """INSERT INTO github_repos (full_name, installation_id, last_push_at, last_push_ref)
           VALUES ($1, $2, now(), $3)
           ON CONFLICT (full_name) DO UPDATE
             SET installation_id = EXCLUDED.installation_id,
                 removed_at = NULL,
                 last_push_at = now(),
                 last_push_ref = EXCLUDED.last_push_ref""",
        repo, installation_id, ref)


# ---------------------------------------------------------------------------
# Overviews for the admin page and status (part 2 also uses _project_repos)
# ---------------------------------------------------------------------------

async def _project_repos(conn: asyncpg.Connection) -> list[tuple[str, str]]:
    """(project_id, 'owner/name') of all active projects with a parsable github_repo."""
    rows = await conn.fetch(
        "SELECT id, properties->>'github_repo' AS repo FROM nodes "
        "WHERE status = 'active' AND kind = 'project' "
        "  AND coalesce(properties->>'github_repo', '') <> ''")
    out: list[tuple[str, str]] = []
    for r in rows:
        repo = normalize_repo(r["repo"])
        if repo:
            out.append((str(r["id"]), repo))
    return out


def _owner_map(project_repos: list[tuple[str, str]]) -> dict[str, str]:
    """lower(owner) → spelling from the first project (GitHub logins are
    case-insensitive)."""
    owners: dict[str, str] = {}
    for _pid, repo in project_repos:
        owner = repo_owner(repo)
        owners.setdefault(owner.lower(), owner)
    return owners


async def list_installations(conn: asyncpg.Connection) -> list[dict]:
    """All known installations (also deleted/suspended, active=False).
    foreign = account appears in no project.github_repo owner (public app →
    make foreign installations visible, hint "uninstall at GitHub")."""
    owners = _owner_map(await _project_repos(conn))
    rows = await conn.fetch(
        """SELECT i.installation_id, i.account_login, i.account_type,
                  i.repository_selection, i.suspended_at, i.deleted_at, i.created_at,
                  (SELECT count(*) FROM github_repos r
                    WHERE r.installation_id = i.installation_id
                      AND r.removed_at IS NULL) AS repo_count
           FROM github_installations i
           ORDER BY lower(i.account_login), i.installation_id""")
    return [{
        "installation_id": int(r["installation_id"]),
        "account_login": r["account_login"],
        "account_type": r["account_type"],
        "repository_selection": r["repository_selection"],
        "repo_count": int(r["repo_count"]),
        "active": r["deleted_at"] is None and r["suspended_at"] is None,
        "foreign": r["account_login"].lower() not in owners,
        "created_at": r["created_at"],
    } for r in rows]


async def owner_checklist(conn: asyncpg.Connection) -> list[dict]:
    """Per owner from all active project.github_repo: installed (active installation
    with this account), repo_count (repos of this installation without removed_at),
    install_url (None without an app). Sorted by owner."""
    owners = _owner_map(await _project_repos(conn))
    if not owners:
        return []
    slug = await conn.fetchval("SELECT slug FROM github_app WHERE id = 1")
    url = install_url(slug) if slug else None
    rows = await conn.fetch(
        """SELECT lower(i.account_login) AS owner,
                  count(r.full_name) FILTER (WHERE r.removed_at IS NULL) AS repo_count
           FROM github_installations i
           LEFT JOIN github_repos r ON r.installation_id = i.installation_id
           WHERE i.deleted_at IS NULL AND i.suspended_at IS NULL
             AND lower(i.account_login) = ANY($1::text[])
           GROUP BY lower(i.account_login)""", list(owners))
    installed = {r["owner"]: int(r["repo_count"]) for r in rows}
    return [{"owner": owners[key], "installed": key in installed,
             "repo_count": installed.get(key, 0), "install_url": url}
            for key in sorted(owners)]
