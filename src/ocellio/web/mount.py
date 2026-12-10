"""Router aggregation + FastAPI wiring for the S4 web shell.

Exports web_router (a prefix-less APIRouter aggregating all S4 routes) and
mount_web(app), called by ocellio.api.create_app() after the auth routers,
before the lifespan-managed /mcp mount. Registers the RedirectToLogin → 302
exception handler and mounts /static.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from ocellio.web.about_page import router as about_router
from ocellio.web.admin import router as admin_router
from ocellio.web.admin_users import router as admin_users_router
from ocellio.web.agents import router as agents_router
from ocellio.web.admin_ops import router as admin_ops_router
from ocellio.web.api import router as api_router
from ocellio.web.bootstrap import router as bootstrap_router
from ocellio.web.deps import RedirectToLogin, validate_next
from ocellio.web.settings_page import router as settings_router
from ocellio.web.identity import router as identity_router
from ocellio.web.i18n import LocaleMiddleware
from ocellio.web.integrations import router as integrations_router
from ocellio.web.lang import router as lang_router
from ocellio.web.onboarding import router as onboarding_router
from ocellio.web.pages import router as pages_router
from ocellio.web.projects import router as projects_router
from ocellio.web.proposals import router as proposals_router
from ocellio.web.pulse import router as pulse_router
from ocellio.web.shares import router as shares_router
from ocellio.web.signin_settings import router as signin_settings_router
from ocellio.web.templates import ASSET_V
from ocellio.web.webhooks import router as webhooks_router

web_router = APIRouter()
web_router.include_router(pages_router)
web_router.include_router(pulse_router)
web_router.include_router(projects_router)
web_router.include_router(api_router)
web_router.include_router(shares_router)
web_router.include_router(bootstrap_router)
web_router.include_router(onboarding_router)
web_router.include_router(identity_router)
# Before settings_router: its /settings/{section} would answer /settings/about.
web_router.include_router(about_router)
web_router.include_router(settings_router)
web_router.include_router(signin_settings_router)
web_router.include_router(agents_router)
web_router.include_router(admin_router)
web_router.include_router(admin_users_router)
web_router.include_router(admin_ops_router)
web_router.include_router(proposals_router)
web_router.include_router(webhooks_router)
web_router.include_router(integrations_router)
web_router.include_router(lang_router)

_STATIC_DIR = Path(__file__).parent / "static"


def mount_web(app: FastAPI) -> None:
    """Wire S4 into the FastAPI app: router + /static + RedirectToLogin handler."""
    app.include_router(web_router)
    app.add_middleware(LocaleMiddleware)
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    # Versioned alias: a new ASSET_V = a new path CF has never cached → fresh
    # fetch without a manual purge (this zone's CF ignores query strings).
    app.mount(f"/assets/{ASSET_V}", StaticFiles(directory=str(_STATIC_DIR)), name="assets")

    @app.exception_handler(RedirectToLogin)
    async def _redirect_to_login(request: Request, exc: RedirectToLogin):
        nxt = validate_next(exc.next_path)
        if nxt == "/":
            target = "/login"
        else:
            # URL-encode the validated path before reflecting it into the query
            # string (validate_next already rejects non-'/'-prefixed values).
            # safe="/" ONLY: an unencoded '&' inside next's own query would be
            # parsed as a top-level /login param and truncate next (drops the
            # OAuth ?code=&state= on the re-login round-trip).
            target = "/login?next=" + quote(nxt, safe="/")
        return RedirectResponse(target, status_code=302)
