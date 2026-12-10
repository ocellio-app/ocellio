"""Language switch for the web UI (task 06b09311).

GET /lang/{code}?next=/path sets the ocellio_lang cookie and sends the browser
back to a local path. It works before sign-in (login page) and after (settings).
Only a supported code is stored; anything else falls back to English.
With a valid session the choice is also saved on the account (users.locale),
so it follows the person to other devices.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from ocellio.auth.sessions import resolve_session_row
from ocellio.web.deps import validate_next
from ocellio.web.i18n import LANG_COOKIE, LANG_COOKIE_MAX_AGE, normalize
from ocellio.web.i18n_js import catalog_script, catalog_version

router = APIRouter()


@router.get("/lang/{code}")
async def switch_language(request: Request, code: str,
                          next: str | None = None) -> RedirectResponse:  # noqa: A002
    lang = normalize(code)
    session = await resolve_session_row(request, request.app.state.pool)
    if session is not None:
        async with request.app.state.pool.acquire() as conn:
            await conn.execute("UPDATE users SET locale = $1 WHERE id = $2::uuid",
                               lang, session["user_id"])
    resp = RedirectResponse(validate_next(next), status_code=303)
    resp.set_cookie(LANG_COOKIE, lang, max_age=LANG_COOKIE_MAX_AGE,
                    path="/", httponly=True, secure=True, samesite="lax")
    return resp


@router.get("/i18n/{version}/{lang}.js")
async def script_catalog(version: str, lang: str) -> Response:
    """The catalog for the browser scripts (web/i18n_js.py). Public like the
    login page; the current version is cached for good (its path changes with
    the catalog), an old one is served fresh so a stale page still works."""
    current = version == catalog_version()
    cache = "public, max-age=31536000, immutable" if current else "no-cache"
    return Response(catalog_script(normalize(lang)),
                    media_type="text/javascript; charset=utf-8",
                    headers={"Cache-Control": cache})
