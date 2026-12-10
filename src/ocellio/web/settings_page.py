"""Settings (S5-D, reworked for M1, task 06ad32b9).

Owner 2026-11-27: the old single page was "overloaded and illogical in flow".
Owner 2026-12-08 (decision 06b17bf7), after mockups: two groups. "You" holds
the own account (overview, profile, sign-in & security, agents & apps, shared
links), "Workspace" what admins set for everyone (members, integrations, logs);
the sidebar lives in web/settings_nav.py.

- ``/settings`` is an overview: a three-step setup checklist (passkey, first
  agent, first connected app) and one card per area with what it is for.
- ``/settings/{section}`` shows one area: profile & language, sign-in &
  security (passkeys, signed-in devices, sign-in tokens), agents & apps
  (agents, the apps approved in the browser, script keys folded at the end).
- ``/settings/integrations`` and ``/settings/logs`` (admins) gather the
  existing admin pages behind one entry each.
- ``/einstellungen`` and ``/settings/advanced`` answer 301; the actions (POST)
  live unchanged in identity.py and agents.py and return to the matching page.

Read-only aggregation: data comes from the tested helpers in identity.py and
agents.py. Session-gated like before.
"""
from __future__ import annotations

from typing import Annotated, Any

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from ocellio.auth import webhook_sources as ws
from ocellio.auth.csrf import generate_csrf_token, set_csrf_cookie
from ocellio.auth.issuer_config import IssuerConfigError, load_issuer_config
from ocellio.auth.sessions import resolve_session_row
from ocellio.auth.passkeys import count_passkeys_for_user
from ocellio.auth.signin_method import effective_method, stored_method
from ocellio.integrations import github_app
from ocellio.settings import settings
from ocellio.web.agents import agents_data
from ocellio.web.deps import get_pool, require_session
from ocellio.web.agent_prompts import agent_prompts
from ocellio.web.i18n import gettext as _
from ocellio.web.identity import (
    _clients_data,
    _passkeys_data,
    _sessions_data,
    _tokens_data,
)
from ocellio.web.templates import render

router = APIRouter(tags=["web-einstellungen"])

# Which sections of settings.html each sub-page shows. Script keys (tokens
# without an agent) close the agents page (decision 06b17bf7).
SECTIONS: dict[str, tuple[str, ...]] = {
    "profile": ("profile", "language"),
    "sign-in": ("signin_method", "passkeys", "sessions", "tokens"),
    "agents": ("agents", "clients", "loose_tokens"),
}


def section_titles() -> dict[str, str]:
    """Page title per sub-page, in the request language."""
    return {"profile": _("Profile"), "sign-in": _("Sign-in & security"),
            "agents": _("Agents & apps")}


def section_ledes() -> dict[str, str]:
    """One line under the page title; the overview cards show the same text."""
    return {
        "profile": _("Your name as others see it, and the language of menus and buttons."),
        "sign-in": _("How you get in: passkeys on your devices, sign-in tokens and the devices "
                     "that are signed in."),
        "agents": _("Who works in your name: agents with a key, apps you approved in the "
                    "browser, and script keys for tools."),
    }


async def _settings_data(request: Request, pool: asyncpg.Pool) -> dict[str, Any]:
    auth = await require_session(request, pool)
    # The current session needs the cookie, so resolve it before the pooled block.
    current = await resolve_session_row(request, pool)
    current_id = current["id"] if current else None
    async with pool.acquire() as conn:
        pk = await _passkeys_data(conn, auth.user_id)
        se = await _sessions_data(conn, auth.user_id, current_id)
        tk = await _tokens_data(conn, auth.user_id, is_admin=auth.scope.is_admin())
        cl = await _clients_data(conn, auth.user_id)
        ag = await agents_data(conn, auth.user_id, tk["contexts"], tk["kinds"])
        # Task 06b18320: sign-in method (stored choice, what is in force, passkeys)
        si = {"signin_stored": await stored_method(conn, auth.user_id),
              "signin": await effective_method(conn, auth.user_id),
              "passkey_n": await count_passkeys_for_user(conn, auth.user_id)}
    return {**pk, **se, **tk, **cl, **ag, **si}


def _render_with_csrf(template: str, request: Request, **ctx: Any):
    token = generate_csrf_token()
    resp = render(template, request, show_nav=True, csrf_token=token, **ctx)
    set_csrf_cookie(resp, token)
    return resp


def setup_steps(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The setup checklist: what a new person does first, in order."""
    agents = data.get("agents") or []
    return [
        {"title": _("Add a passkey"),
         "text": _("Sign in without a password, on this device."),
         "done": bool(data.get("passkeys")), "href": "/settings/sign-in"},
        {"title": _("Create your first agent"),
         "text": _("An agent writes to your graph in your name, for example Claude Code."),
         "done": any(a.get("is_active") for a in agents), "href": "/settings/agents"},
        {"title": _("Connect an app"),
         "text": _("Approve claude.ai or another app once in the browser, or give an "
                   "agent its key."),
         "done": bool(data.get("clients")) or any(a.get("last_used_at") for a in agents),
         "href": "/settings/agents"},
    ]


@router.get("/einstellungen")
async def settings_moved() -> RedirectResponse:
    """Old German path (owner 2026-11-27: "English + redirect")."""
    return RedirectResponse("/settings", status_code=301)


@router.get("/settings")
async def settings_overview(request: Request,
                            pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    data = await _settings_data(request, pool)
    steps = setup_steps(data)
    titles, ledes = section_titles(), section_ledes()
    cards = [(f"/settings/{k}", titles[k], ledes[k]) for k in ("profile", "sign-in", "agents")]
    cards += [
        ("/settings/prompts", _("Agent prompts"),
         _("Texts to hand to an agent so it uses ocellio as its memory, knowledge graph "
           "and project tracker.")),
        ("/shares", _("Shared links"),
         _("Read-only links you created for people without an account.")),
    ]
    return _render_with_csrf("settings_overview.html", request, steps=steps,
                             steps_done=sum(1 for s in steps if s["done"]), cards=cards)


@router.get("/settings/prompts")
async def settings_prompts(request: Request,
                           pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Agent prompts to copy (owner 2026-12-08: "im Menü / Settings bitte einen
    bereich mit einem einfachen überblick der prompts")."""
    await require_session(request, pool)
    return render("settings_prompts.html", request, show_nav=True, prompts=agent_prompts())


@router.get("/settings/advanced")
async def settings_advanced_moved() -> RedirectResponse:
    """Script keys moved under Agents & apps (decision 06b17bf7)."""
    return RedirectResponse("/settings/agents#script-keys", status_code=301)


async def _require_admin(request: Request, pool: asyncpg.Pool):
    """None for an admin, else the 403 page (same text as the admin pages)."""
    auth = await require_session(request, pool)
    if auth.scope.is_admin():
        return None
    return render("error.html", request, status_code=403, code=403,
                  message=_("Admins only."), show_nav=True)


def _issuer_state() -> str:
    """On, off or broken, from the deployment settings (OCELLIO_IDENTITY_*)."""
    try:
        return _("On") if load_issuer_config(settings) else _("Off")
    except IssuerConfigError:
        return _("Configuration error")


@router.get("/settings/integrations")
async def settings_integrations(request: Request,
                                pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Workspace overview of the existing integration pages, with their state."""
    if (denied := await _require_admin(request, pool)) is not None:
        return denied
    async with pool.acquire() as conn:
        app = await github_app.get_app(conn)
        # Same filter as the webhooks page: only generic sources are listed there.
        sources = [s for s in await ws.list_sources(conn)
                   if s.type == "generic" and s.revoked_at is None]
    cards = [
        ("/integrations/github", _("GitHub"),
         _("Commits and pull requests from connected repositories land in the graph."),
         _("Connected") if app else _("Not set up")),
        ("/webhooks", _("Webhooks"),
         _("Other tools send events to ocellio through their own address."),
         _("%(n)s active") % {"n": len(sources)}),
        # No page of its own: the issuer is set in the deployment, so no link.
        (None, _("Identity issuer"),
         _("Agents created at an identity issuer such as koseki write under their own "
           "name. Set up in the deployment."),
         _issuer_state()),
    ]
    return render("settings_hub.html", request, show_nav=True,
                  hub_title=_("Integrations"), cards=cards)


@router.get("/settings/logs")
async def settings_logs(request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Workspace overview of the two existing logs."""
    if (denied := await _require_admin(request, pool)) is not None:
        return denied
    cards = [
        ("/audit", _("Activity log"),
         _("Every change in the graph: who changed what, and when."), None),
        ("/audit/auth", _("Sign-in log"),
         _("Sign-ins, tokens and failed attempts across the workspace."), None),
    ]
    return render("settings_hub.html", request, show_nav=True,
                  hub_title=_("Logs"), cards=cards)


@router.get("/settings/{section}")
async def settings_section(section: str, request: Request,
                           pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    if section not in SECTIONS:
        await require_session(request, pool)
        return render("error.html", request, status_code=404, code=404,
                      message=_("This settings page does not exist."), show_nav=True)
    data = await _settings_data(request, pool)
    return _render_with_csrf("settings.html", request, visible=SECTIONS[section],
                             section=section, section_title=section_titles()[section],
                             section_lede=section_ledes()[section],
                             **data)
