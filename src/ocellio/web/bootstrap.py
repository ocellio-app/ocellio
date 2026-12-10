"""Admin-token passkey bootstrap + no-JS-safe logout (S4 §8, §13.3/§13.4)."""
from __future__ import annotations

from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ocellio.auth.effective import EffectiveDenied, may_open_web_session
from ocellio.auth.csrf import generate_csrf_token, require_csrf_form, set_csrf_cookie
from ocellio.auth.pending import PENDING_COOKIE, clear_pending_cookie, consume_pending
from ocellio.auth.resolve import resolve_scope_from_token
from ocellio.auth.sessions import (
    COOKIE_NAME,
    clear_session_cookie,
    create_session,
    revoke_session,
    set_session_cookie,
)
from ocellio.web.deps import get_pool
from ocellio.web.templates import render

router = APIRouter(tags=["web-bootstrap"])


async def _admin_has_passkey(conn: asyncpg.Connection) -> bool:
    return bool(await conn.fetchval(
        """SELECT 1 FROM passkeys p JOIN users u ON u.id = p.user_id
            WHERE u.is_admin LIMIT 1"""))


@router.get("/bootstrap")
async def bootstrap_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    async with pool.acquire() as conn:
        if await _admin_has_passkey(conn):
            return RedirectResponse("/login", status_code=302)
    token = generate_csrf_token()
    resp = render("bootstrap.html", request, show_nav=False, csrf_token=token)
    set_csrf_cookie(resp, token)
    return resp


@router.post("/bootstrap/session")
async def bootstrap_session(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"detail": "missing_credentials"})
    token = auth_header[len("Bearer "):].strip()
    async with pool.acquire() as conn:
        if await _admin_has_passkey(conn):
            return JSONResponse(status_code=403, content={"detail": "bootstrap_closed"})
        try:
            auth = await resolve_scope_from_token(conn, token, allow_env_admin=True)
        except EffectiveDenied:
            auth = None
        # a48: a context/kind-limited admin token gets no web session either.
        if (auth is None or not auth.scope.is_admin() or not auth.opens_web_session()
                or not await may_open_web_session(conn, auth.user_id)):
            return JSONResponse(status_code=401, content={"detail": "invalid_admin_token"})
        session_token = await create_session(conn, auth.user_id)
    resp = JSONResponse(content={"ok": True})
    set_session_cookie(resp, session_token)
    set_csrf_cookie(resp, generate_csrf_token())
    return resp


@router.post("/logout")
async def logout(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                 csrf_token: Annotated[str, Form()] = ""):
    require_csrf_form(request, csrf_token)
    cookie_value = request.cookies.get(COOKIE_NAME, "")
    if cookie_value:
        async with pool.acquire() as conn:
            await revoke_session(conn, cookie_value)
    # v1 parity: logout also discards any half-finished token-login state.
    pending_cookie = request.cookies.get(PENDING_COOKIE, "")
    if pending_cookie:
        async with pool.acquire() as conn:
            await consume_pending(conn, pending_cookie)
    resp = RedirectResponse("/login", status_code=303)
    clear_session_cookie(resp)
    clear_pending_cookie(resp)
    return resp
