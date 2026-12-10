"""GitHub App admin page (/integrations/github, spec §6.1 / plan task 9).

Two states: A "keine App" (ENC key gate, manifest form POST to github.com)
and B "App vorhanden" (header, owner checklist, installations, repos↔projects,
unassigned pushes, secret rotation, remove app).

The web layer only writes config tables (github_app, github_installations,
github_repos, github_pushes); the only graph write (properties.github_repo)
runs via github_app.set_project_repo outside web/ (S4-2 boundary)."""
from __future__ import annotations

import json
import logging
import secrets
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio import crypto
from ocellio.auth.csrf import generate_csrf_token, require_csrf_form, set_csrf_cookie
from ocellio.integrations import github_app
from ocellio.settings import settings
from ocellio.web._projects import active_projects
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.github_text import status_text
from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _
from ocellio.web.security import csp_with_form_action
from ocellio.web.templates import render

_log = logging.getLogger("ocellio.web.integrations")

router = APIRouter(tags=["web-integrations"])

_SETTINGS_PATH = "/integrations/github"
_CALLBACK_PATH = "/integrations/github/callback"
_STATE_COOKIE = "gh_app_state"
_STATE_MAX_AGE = 3600
_GITHUB_NEW_APP_URL = "https://github.com/settings/apps/new"

ADMIN_ONLY_MSG = N_("Admins only.")
CANCELLED_MSG = N_("Creating the app on GitHub was cancelled.")

# Flash texts per GitHubAppError.code (spec §6.1); translated on use.
ERROR_FLASH: dict[str, str] = {
    "enc_key_missing": N_("OCELLIO_WEBHOOK_ENC_KEY is missing or invalid — set the key, "
                          "restart, then create the app again."),
    "state_mismatch": N_("The return from GitHub could not be matched (state) — please "
                         "create the app again."),
    "code_expired": N_("The code from GitHub has expired or is invalid — please create "
                       "the app again."),
    "network_error": N_("GitHub could not be reached — please try again later."),
    "crypto_error": N_("The webhook secret could not be encrypted — check "
                       "OCELLIO_WEBHOOK_ENC_KEY."),
    "conversion_invalid": N_("GitHub sent an unexpected response — please create the app "
                             "again."),
}


def _enc_ok() -> bool:
    """Fail-closed BEFORE the click (spec §3.1): the create button only appears if
    the Fernet key actually loads — otherwise the app exists at GitHub but the
    secret delivered once could not be stored."""
    try:
        crypto._fernet()
    except crypto.WebhookCryptoError:
        return False
    return True


def _to_settings(msg: str) -> RedirectResponse:
    resp = RedirectResponse(_SETTINGS_PATH, status_code=303)
    set_flash(resp, msg=msg)
    return resp


def _str_project_ids(rows: list[dict]) -> list[dict]:
    """Overview rows: project_id as str (the template compares with dropdown values)."""
    for r in rows:
        r["project_id"] = str(r["project_id"]) if r.get("project_id") else None
    return rows


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

@router.get(_SETTINGS_PATH)
async def github_settings_page(request: Request,
                               pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return render("error.html", request, status_code=403, code=403,
                      message=_(ADMIN_ONLY_MSG), show_nav=True)
    async with pool.acquire() as conn:
        app = await github_app.get_app(conn)
        projects = await active_projects(conn)
        installations: list[dict] = []
        checklist: list[dict] = []
        repos: list[dict] = []
        unassigned: list[dict] = []
        if app is not None:
            installations = await github_app.list_installations(conn)
            checklist = await github_app.owner_checklist(conn)
            repos = _str_project_ids(await github_app.project_repos_overview(conn))
            unassigned = await github_app.unassigned_pushes(conn, days=7)
    state = secrets.token_urlsafe(32)
    token = generate_csrf_token()
    resp = render(
        "github_settings.html", request, show_nav=True, csrf_token=token,
        app=app, enc_ok=_enc_ok(), secret_ok=bool(app and app["secret_ok"]),
        manifest_json=json.dumps(github_app.build_manifest(settings.rp_origin)),
        state=state, github_new_app_url=f"{_GITHUB_NEW_APP_URL}?state={state}",
        installations=installations, owner_checklist=checklist, repos=repos,
        unassigned=unassigned, projects=projects,
        status_text=status_text)
    set_csrf_cookie(resp, token)
    # state for the manifest return (spec §6.1): httpOnly, bound to the callback path,
    # lax — survives GitHub's top-level GET back to us.
    resp.set_cookie(_STATE_COOKIE, state, max_age=_STATE_MAX_AGE, httponly=True,
                    secure=True, samesite="lax", path=_CALLBACK_PATH)
    # The manifest form POST goes to github.com: only THIS response widens form-action.
    return csp_with_form_action(resp, "https://github.com")


# ---------------------------------------------------------------------------
# Manifest-Callback (Conversion → Speichern)
# ---------------------------------------------------------------------------

@router.get(_CALLBACK_PATH)
async def github_app_callback(request: Request,
                              pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                              code: str = "", state: str = ""):
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return _to_settings(_(ADMIN_ONLY_MSG))
    cookie_state = request.cookies.get(_STATE_COOKIE)
    resp = RedirectResponse(_SETTINGS_PATH, status_code=303)
    resp.delete_cookie(_STATE_COOKIE, path=_CALLBACK_PATH)
    if request.query_params.get("error"):
        # ?error= can be influenced by third parties (lax session cookie + cross-site GET) —
        # never reflect it: log it, show a static message.
        _log.info("github app callback error=%r", request.query_params["error"][:100])
        set_flash(resp, msg=_(CANCELLED_MSG))
        return resp
    if (not code or not state or not cookie_state
            or not secrets.compare_digest(state.encode(), cookie_state.encode())):
        set_flash(resp, msg=_(ERROR_FLASH["state_mismatch"]))
        return resp
    if not _enc_ok():
        set_flash(resp, msg=_(ERROR_FLASH["enc_key_missing"]))
        return resp
    try:
        app = await github_app.convert_manifest(code)
        async with pool.acquire() as conn:
            await github_app.store_app(
                conn, app_id=app["app_id"], slug=app["slug"], name=app["name"],
                html_url=app["html_url"], owner_login=app.get("owner_login"),
                webhook_secret=app["webhook_secret"], created_by=auth.user_id)
    except github_app.GitHubAppError as exc:
        _log.warning("github app conversion failed: %s", exc.code)
        set_flash(resp, msg=_(ERROR_FLASH.get(exc.code, ERROR_FLASH["conversion_invalid"])))
        return resp
    except crypto.WebhookCryptoError:
        set_flash(resp, msg=_(ERROR_FLASH["crypto_error"]))
        return resp
    set_flash(resp, msg=_("GitHub app “%(name)s” created — now install it on your "
                          "accounts.") % {"name": app["name"]})
    return resp


# ---------------------------------------------------------------------------
# Assign / unassign repo ↔ project (only graph write, outside web/)
# ---------------------------------------------------------------------------

@router.post("/integrations/github/assign")
async def github_assign(request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                        csrf_token: Annotated[str, Form()] = "",
                        repo: Annotated[str, Form()] = "",
                        project_id: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return _to_settings(_(ADMIN_ONLY_MSG))
    require_csrf_form(request, csrf_token)
    repo_n = github_app.normalize_repo(repo)
    if not repo_n:
        return _to_settings(_("Invalid repo."))
    project_id = project_id.strip()
    if not project_id:
        # Unassign: every active project with this repo loses the key. The
        # repo comparison is case-insensitive like everywhere else in the GitHub path
        # (GitHub semantics): github_repos carries GitHub's spelling,
        # properties.github_repo is free text — otherwise unassigning by the
        # lower-case spelling would not find the capitalised project and the page
        # would report success without having unassigned anything. Every write is
        # evaluated — set_project_repo returns False for an unknown/inactive
        # project or a domain error, which must not pass as success.
        # No matching project → all([]) is True: unassigning stays idempotent.
        async with pool.acquire() as conn:
            projects = await active_projects(conn)
        repo_key = repo_n.lower()
        matching = [p for p in projects
                    if p["github_repo"] and p["github_repo"].lower() == repo_key]
        results = [await github_app.set_project_repo(pool, p["id"], None,
                                                     actor=auth.actor_id)
                   for p in matching]
        return _to_settings(_("Connection removed.") if all(results)
                            else _("Removing failed — please try again."))
    if not is_valid_uuid(project_id):
        return _to_settings(_("Project not found."))
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT title FROM nodes WHERE id=$1::uuid AND status='active' AND kind='project'",
            project_id)
    if row is None:
        return _to_settings(_("Project not found."))
    ok = await github_app.set_project_repo(pool, project_id, repo_n, actor=auth.actor_id)
    if not ok:
        return _to_settings(_("Assignment failed — please try again."))
    async with pool.acquire() as conn:
        adopted = await github_app.assign_unassigned_pushes(conn, repo=repo_n,
                                                            project_id=project_id)
    _log.info("github repo %s → project %s (%d pushes adopted)", repo_n, project_id, adopted)
    return _to_settings(_("%(repo)s ↔ %(project)s connected.")
                        % {"repo": repo_n, "project": row["title"]})


# ---------------------------------------------------------------------------
# Secret-Rotation / App entfernen
# ---------------------------------------------------------------------------

@router.post("/integrations/github/secret")
async def github_secret(request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                        csrf_token: Annotated[str, Form()] = "",
                        secret: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return _to_settings(_(ADMIN_ONLY_MSG))
    require_csrf_form(request, csrf_token)
    secret = secret.strip()
    if not secret:
        return _to_settings(_("Please paste the webhook secret."))
    async with pool.acquire() as conn:
        if await github_app.get_app(conn) is None:
            return _to_settings(_("No GitHub app yet."))
        try:
            await github_app.set_webhook_secret(conn, secret)
        except crypto.WebhookCryptoError:
            return _to_settings(_(ERROR_FLASH["crypto_error"]))
    return _to_settings(_("Webhook secret saved."))


@router.post("/integrations/github/clear")
async def github_clear(request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return _to_settings(_(ADMIN_ONLY_MSG))
    require_csrf_form(request, csrf_token)
    async with pool.acquire() as conn:
        await github_app.clear_app(conn)
    return _to_settings(_("GitHub app removed."))
