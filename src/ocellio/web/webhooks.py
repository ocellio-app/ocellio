"""Admin management of generic webhook sources (/webhooks). Session+admin-
gated. Writes only the config table webhook_sources; the graph is never
touched here (S4-2). Since the GitHub App (spec 2026-09-09) ONLY
generic sources (whk_ token for POST /hooks/generic) are created here; the
revoked github rows of the old kind are no longer visible at all since
phase 2 (spec §8) — the page filters on type == "generic". The token shown
once travels via the flash cookie."""
from __future__ import annotations

import re
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth import webhook_sources as ws
from ocellio.auth.csrf import generate_csrf_token, require_csrf_form, set_csrf_cookie
from ocellio.auth.scope import AuthContext, Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.settings import settings
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _
from ocellio.web.templates import render

router = APIRouter(tags=["web-webhooks"])

_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_NOT_FOUND = N_("Source not found.")


def _deny_non_admin(auth: AuthContext, request: Request):
    if not auth.scope.is_admin():
        return render("error.html", request, status_code=403, code=403,
                      message=_("Admins only."), show_nav=True)
    return None


def _csrf_render(template: str, request: Request, **ctx):
    token = generate_csrf_token()
    resp = render(template, request, show_nav=True, csrf_token=token, **ctx)
    set_csrf_cookie(resp, token)
    return resp


def _slugify(name: str) -> str:
    s = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return s or "source"


async def _contexts_and_kinds(conn) -> tuple[list[str], list[str]]:
    contexts = [r["context"] for r in await conn.fetch(
        "SELECT DISTINCT context FROM nodes WHERE status='active' ORDER BY context")]
    kinds = [r["kind"] for r in await conn.fetch(
        "SELECT DISTINCT kind FROM nodes WHERE status='active' AND kind IS NOT NULL ORDER BY kind")]
    return contexts, kinds


@router.get("/webhooks")
async def webhooks_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (denied := _deny_non_admin(auth, request)) is not None:
        return denied
    async with pool.acquire() as conn:
        # list_sources has no revoked_at filter: without the type filter the github rows
        # revoked by 0025 would remain in the table and counter.
        sources = [s for s in await ws.list_sources(conn) if s.type == "generic"]
        contexts, kinds = await _contexts_and_kinds(conn)
    # Proxy-aware like mcp_endpoint: base_url carries the forwarded host.
    hook_url = str(request.base_url).rstrip("/") + "/hooks/generic"
    return _csrf_render("webhooks.html", request, sources=sources,
                        hook_url=hook_url,
                        contexts=contexts, kinds=kinds,
                        permissions=["read", "write"],
                        max_sources=settings.max_webhook_sources)


@router.post("/webhooks/create")
async def webhook_create(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = "",
                         name: Annotated[str, Form()] = "",
                         slug: Annotated[str, Form()] = "",
                         type: Annotated[str, Form()] = "generic",
                         permission: Annotated[str, Form()] = "write",
                         target_context: Annotated[str, Form()] = "",
                         scope_contexts: Annotated[list[str], Form()] = [],
                         scope_kinds: Annotated[list[str], Form()] = []):
    auth = await require_session(request, pool)
    if (denied := _deny_non_admin(auth, request)) is not None:
        return denied
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/webhooks", status_code=303)

    # The type field no longer exists in the form; old bookmarks/forms
    # with type=github fail closed into a notice instead of a write.
    if type != "generic":
        set_flash(resp, msg=_("GitHub sources are created through the GitHub app: "
                              "/integrations/github"))
        return resp
    if not name.strip():
        set_flash(resp, msg=_("Name is required."))
        return resp
    if permission not in ("read", "write"):
        set_flash(resp, msg=_("Invalid permission."))
        return resp
    if not target_context.strip():
        set_flash(resp, msg=_("Target context is required."))
        return resp

    scope = Scope(permission=permission,
                  contexts=scope_contexts or None, kinds=scope_kinds or None)
    slug_val = _slugify(slug or name)
    try:
        async with pool.acquire() as conn:
            _src, token = await ws.create_source(
                conn, name=name.strip()[:200], slug=slug_val, type="generic",
                scope=scope, target_context=target_context.strip(),
                created_by=auth.user_id)
    except ws.WebhookLimitError:
        set_flash(resp, msg=_("Limit reached: at most %(n)s active sources.")
                  % {"n": settings.max_webhook_sources})
        return resp
    except asyncpg.UniqueViolationError:
        set_flash(resp, msg=_("Slug “%(slug)s” already exists.") % {"slug": slug_val})
        return resp
    except InvalidScopeValue:
        # Only a forged form sends empty checkbox values.
        set_flash(resp, msg=_("Invalid scope: empty context/kind value."))
        return resp

    set_flash(resp, msg=_("Generic source created — copy the token now, it is shown "
                          "only once."), secret=token)
    return resp


@router.post("/webhooks/{source_id}/toggle")
async def webhook_toggle(source_id: str, request: Request,
                         pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = "",
                         enabled: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (denied := _deny_non_admin(auth, request)) is not None:
        return denied
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/webhooks", status_code=303)
    if not is_valid_uuid(source_id):
        set_flash(resp, msg=_(_NOT_FOUND))
        return resp
    async with pool.acquire() as conn:
        ok = await ws.set_enabled(conn, source_id, enabled == "true")
    set_flash(resp, msg=_("Updated.") if ok else _(_NOT_FOUND))
    return resp


@router.post("/webhooks/{source_id}/revoke")
async def webhook_revoke(source_id: str, request: Request,
                         pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (denied := _deny_non_admin(auth, request)) is not None:
        return denied
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/webhooks", status_code=303)
    if not is_valid_uuid(source_id):
        set_flash(resp, msg=_(_NOT_FOUND))
        return resp
    async with pool.acquire() as conn:
        ok = await ws.revoke_source(conn, source_id)
    set_flash(resp, msg=_("Source revoked.") if ok else _(_NOT_FOUND))
    return resp
