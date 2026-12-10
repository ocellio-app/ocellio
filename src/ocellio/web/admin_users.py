"""AO3: admin detail page /users/{id} — rename (G6), ceiling of a person
(ADR-AO §3.5), owner change of an agent with its history (E4, G9).

Admin + session gated like /users; every POST is CSRF-protected; the rules
(and their auth_events trail) live in auth.principals_admin.
"""
from __future__ import annotations

from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.csrf import require_csrf_form
from ocellio.auth.principals_admin import (
    PrincipalChangeRefused,
    owner_history,
    rename_user,
    set_ceiling,
    set_owner,
)
from ocellio.client_ip import real_client_ip
from ocellio.web.admin import _contexts_and_kinds, _csrf_render, _deny_non_admin
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import gettext as _
from ocellio.web.refusals import refusal_text
from ocellio.web.templates import render

router = APIRouter(tags=["web-admin-users"])


def _ctx(request: Request) -> dict:
    return {"ip": real_client_ip(request), "user_agent": request.headers.get("user-agent")}


@router.get("/users/{user_id}")
async def user_detail(user_id: str, request: Request,
                      pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    row = None
    if is_valid_uuid(user_id):
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT u.id::text AS id, u.name, u.email, u.is_admin, u.is_active, "
                "u.principal_type, u.owner_id::text AS owner_id, o.name AS owner_name, "
                "u.ceiling_permission, u.ceiling_contexts, u.ceiling_kinds, u.created_at, "
                "u.signin_method "
                "FROM users u LEFT JOIN users o ON o.id = u.owner_id WHERE u.id = $1::uuid",
                user_id)
            if row is not None:
                contexts, kinds = await _contexts_and_kinds(conn)
                is_agent = row["principal_type"] == "agent"
                history = await owner_history(conn, user_id) if is_agent else []
                owners = [dict(r) for r in await conn.fetch(
                    "SELECT id::text AS id, name FROM users WHERE principal_type = 'human' "
                    "AND is_active ORDER BY lower(name)")] if is_agent else []
                agents = [dict(r) for r in await conn.fetch(
                    "SELECT id::text AS id, name, is_active FROM users "
                    "WHERE owner_id = $1::uuid ORDER BY is_active DESC, lower(name)",
                    user_id)] if not is_agent else []
    if row is None:
        return render("error.html", request, status_code=404, code=404,
                      message=_("User not found."), show_nav=True)
    u = dict(row)
    # Known values plus whatever the ceiling already holds (a context may have
    # no active node left) so a save never drops a limit silently.
    contexts = sorted(set(contexts) | set(u["ceiling_contexts"] or []))
    kinds = sorted(set(kinds) | set(u["ceiling_kinds"] or []))
    return _csrf_render("user_detail.html", request, u=u, history=history,
                        owners=owners, agents=agents, contexts=contexts, kinds=kinds,
                        current_user_id=auth.user_id)


def _back(user_id: str) -> RedirectResponse:
    target = f"/users/{user_id}" if is_valid_uuid(user_id) else "/users"
    return RedirectResponse(target, status_code=303)


@router.post("/users/{user_id}/rename")
async def user_rename(user_id: str, request: Request,
                      pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                      csrf_token: Annotated[str, Form()] = "",
                      name: Annotated[str, Form()] = "",
                      email: Annotated[str | None, Form()] = None):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = _back(user_id)
    try:
        async with pool.acquire() as conn:
            changed = await rename_user(conn, user_id=user_id, name=name, email=email,
                                        changed_by=auth.actor_id, **_ctx(request))
    except PrincipalChangeRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Saved.") if changed else _("Nothing changed."))
    return resp


@router.post("/users/{user_id}/ceiling")
async def user_ceiling(user_id: str, request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       permission: Annotated[str, Form()] = "",
                       scope_contexts: Annotated[list[str], Form()] = [],
                       scope_kinds: Annotated[list[str], Form()] = []):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = _back(user_id)
    try:
        async with pool.acquire() as conn:
            changed = await set_ceiling(
                conn, user_id=user_id, permission=permission or None,
                contexts=scope_contexts or None, kinds=scope_kinds or None,
                changed_by=auth.actor_id, **_ctx(request))
    except PrincipalChangeRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Rights limit saved.") if changed else _("Nothing changed."))
    return resp


@router.post("/users/{user_id}/owner")
async def user_owner(user_id: str, request: Request,
                     pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                     csrf_token: Annotated[str, Form()] = "",
                     owner_id: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = _back(user_id)
    try:
        async with pool.acquire() as conn:
            changed = await set_owner(conn, agent_id=user_id, new_owner_id=owner_id,
                                      changed_by=auth.actor_id, **_ctx(request))
    except PrincipalChangeRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=_("Owner changed.") if changed
              else _("Same owner — nothing changed."))
    return resp
