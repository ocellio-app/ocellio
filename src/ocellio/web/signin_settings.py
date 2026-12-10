"""Sign-in method in Settings → Sign-in & security, and the admin's way out
(task 06b18320; owner 2026-12-08, decision "passt. go": the setting belongs to
the account, "Passkey only" is allowed with one passkey after a warning, an
admin can switch it off, the env admin token stays the emergency key)."""
from __future__ import annotations

from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.csrf import require_csrf_form
from ocellio.auth.passkeys import count_passkeys_for_user
from ocellio.auth.signin_method import (
    METHODS, PASSKEY_ONLY, effective_method, set_method, set_signin_cookie, stored_method,
)
from ocellio.client_ip import real_client_ip
from ocellio.web.admin import _deny_non_admin
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import gettext as _

router = APIRouter()


@router.post("/settings/sign-in-method")
async def signin_method_update(request: Request,
                               pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                               csrf_token: Annotated[str, Form()] = "",
                               method: Annotated[str, Form()] = "",
                               confirm: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/sign-in#signin-method", status_code=303)
    if method not in METHODS:
        set_flash(resp, msg=_("Choose a sign-in method."))
        return resp
    async with pool.acquire() as conn:
        passkeys = await count_passkeys_for_user(conn, auth.user_id)
        if method == PASSKEY_ONLY and passkeys == 0:
            set_flash(resp, msg=_("Register a passkey first: with “Passkey only” and no "
                                  "passkey you could not sign in."))
            return resp
        if method == PASSKEY_ONLY and passkeys < 2 and confirm != "yes":
            set_flash(resp, msg=_("You have one passkey. Tick the confirmation to switch "
                                  "to “Passkey only” anyway."))
            return resp
        old = await stored_method(conn, auth.user_id)
        await set_method(conn, auth.user_id, method)
        now_in_force = await effective_method(conn, auth.user_id)
    await emit_auth_event(pool, event_type="signin_method_changed", user_id=auth.user_id,
                          ip=real_client_ip(request), user_agent=request.headers.get("user-agent"),
                          source="web", detail={"old": old or "default", "new": method,
                                                "passkeys": passkeys})
    set_signin_cookie(resp, now_in_force)
    set_flash(resp, msg=_("Sign-in method saved."))
    return resp


@router.post("/users/{user_id}/signin-method-reset")
async def signin_method_reset(user_id: str, request: Request,
                              pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                              csrf_token: Annotated[str, Form()] = ""):
    """Admin: switch "Passkey only" off for an account (back to the default),
    for a person who lost their passkeys."""
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    if not is_valid_uuid(user_id):
        return RedirectResponse("/users", status_code=303)
    resp = RedirectResponse(f"/users/{user_id}", status_code=303)
    async with pool.acquire() as conn:
        old = await stored_method(conn, user_id)
        if old != PASSKEY_ONLY:
            set_flash(resp, msg=_("Nothing changed."))
            return resp
        await set_method(conn, user_id, None)
    await emit_auth_event(pool, event_type="signin_method_changed", user_id=user_id,
                          ip=real_client_ip(request), user_agent=request.headers.get("user-agent"),
                          source="web", detail={"old": old, "new": "default",
                                                "by_admin": auth.user_id})
    set_flash(resp, msg=_("“Passkey only” is off for this account."))
    return resp
