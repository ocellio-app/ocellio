"""AO3: /einstellungen → „Meine Agenten“ (ADR-AO E2, E7; plan G3, G7) and the
own profile (rename, G6). Session-gated (any human with a web session; an
agent never gets one, AO2), CSRF on every POST, owner-scoped in SQL.

Like identity.py the POSTs return to their settings sub-page without an anchor so
the flash and the show-once token box land in the viewport.
"""
from __future__ import annotations

from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.agents import (
    DEFAULT_LIFETIME_DAYS,
    EXPIRY_WARN_DAYS,
    AgentRefused,
    create_agent,
    deactivate_agent,
    list_agents,
    narrow_agent_ceiling,
    owner_choices,
    parse_lifetime,
    rotate_agent_token,
)
from ocellio.auth.csrf import require_csrf_form
from ocellio.auth.principals_admin import PrincipalChangeRefused, rename_user
from ocellio.client_ip import real_client_ip
from ocellio.web.deps import get_pool, require_session, set_flash
from ocellio.web.i18n import gettext as _
from ocellio.web.refusals import refusal_text

router = APIRouter(tags=["web-agents"])


async def agents_data(conn: asyncpg.Connection, user_id: str,
                      contexts: list[str], kinds: list[str]) -> dict:
    """Section data for /einstellungen: own profile, own agents, and what the
    owner may hand out (≤ own ceiling)."""
    me = await conn.fetchrow(
        "SELECT name, email, ceiling_permission, ceiling_contexts, ceiling_kinds "
        "FROM users WHERE id = $1::uuid", str(user_id))
    agents = await list_agents(conn, user_id)
    return {"profile": {"name": me["name"], "email": me["email"]} if me else None,
            "agents": agents,
            "agents_expiring": [a for a in agents if a["is_active"] and a["expiring_soon"]],
            "agent_default_days": DEFAULT_LIFETIME_DAYS,
            "agent_warn_days": EXPIRY_WARN_DAYS,
            **owner_choices(dict(me) if me else {}, contexts, kinds)}


def _ctx(request: Request) -> dict:
    return {"ip": real_client_ip(request), "user_agent": request.headers.get("user-agent")}


@router.post("/agents/create")
async def agent_create(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       name: Annotated[str, Form()] = "",
                       permission: Annotated[str, Form()] = "write",
                       expires_in_days: Annotated[str, Form()] = "",
                       scope_contexts: Annotated[list[str], Form()] = [],
                       scope_kinds: Annotated[list[str], Form()] = []):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/agents", status_code=303)
    try:
        expires_at = parse_lifetime(expires_in_days)
        async with pool.acquire() as conn:
            _agent_id, plaintext = await create_agent(
                conn, owner_id=auth.user_id, name=name, permission=permission,
                contexts=scope_contexts or None, kinds=scope_kinds or None,
                expires_at=expires_at, **_ctx(request))
    except AgentRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Agent '%(name)s' created — copy its token now, it is shown "
                          "only once.") % {"name": name.strip()}, token=plaintext)
    return resp


@router.post("/agents/{agent_id}/rotate")
async def agent_rotate(agent_id: str, request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       expires_in_days: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/agents", status_code=303)
    try:
        expires_at = parse_lifetime(expires_in_days)
        async with pool.acquire() as conn:
            plaintext = await rotate_agent_token(
                conn, owner_id=auth.user_id, agent_id=agent_id, expires_at=expires_at,
                **_ctx(request))
    except AgentRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("New agent token — the old one no longer works. Copy it now, "
                          "it is shown only once."), token=plaintext)
    return resp


@router.post("/agents/{agent_id}/ceiling")
async def agent_narrow(agent_id: str, request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       permission: Annotated[str, Form()] = "",
                       scope_contexts: Annotated[list[str], Form()] = [],
                       scope_kinds: Annotated[list[str], Form()] = []):
    """Narrow an own agent's rights (koseki S1-07; never wider)."""
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/agents", status_code=303)
    try:
        async with pool.acquire() as conn:
            done = await narrow_agent_ceiling(
                conn, owner_id=auth.user_id, agent_id=agent_id, permission=permission,
                contexts=scope_contexts or None, kinds=scope_kinds or None, **_ctx(request))
    except AgentRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Rights narrowed.") if done else _("Rights unchanged."))
    return resp


@router.post("/agents/{agent_id}/deactivate")
async def agent_deactivate(agent_id: str, request: Request,
                           pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                           csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/agents", status_code=303)
    try:
        async with pool.acquire() as conn:
            done = await deactivate_agent(conn, owner_id=auth.user_id, agent_id=agent_id,
                                          **_ctx(request))
    except AgentRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Agent deactivated.") if done else _("Agent is already deactivated."))
    return resp


@router.post("/settings/profile")
@router.post("/einstellungen/profile")  # old path: forms in still-open tabs
async def profile_update(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = "",
                         name: Annotated[str, Form()] = "",
                         email: Annotated[str, Form()] = ""):
    """G6: every person changes their own name and email."""
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/profile", status_code=303)
    try:
        async with pool.acquire() as conn:
            changed = await rename_user(conn, user_id=auth.user_id, name=name,
                                        email=email, changed_by=auth.actor_id,
                                        **_ctx(request))
    except PrincipalChangeRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Profile saved.") if changed else _("Nothing changed."))
    return resp
