"""Settings → About (task 06b1aa53): version and source for everyone; health,
graph, access and runtime for admins, also as diagnostics JSON without secrets."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from ocellio.web.about_data import admin_info, public_info
from ocellio.web.deps import get_pool, require_session
from ocellio.web.i18n import gettext as _
from ocellio.web.templates import render

router = APIRouter()


def _overall(info: dict[str, Any] | None) -> tuple[str, str]:
    """(css state, label) of the whole instance. Without the admin details the
    page only knows that the database answered (it rendered)."""
    if info is None:
        return "ok", _("Running")
    h = info["health"]
    if (h["sidecar_ok"] is False or h["backup_ok"] is False or h["backup_stale"]
            or h["issuer"] == "error"):
        return "warn", _("Needs attention")
    return "ok", _("All systems normal")


@router.get("/settings/about")
async def about(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    info = None
    if auth.scope.is_admin():
        info = await admin_info(pool, base_url=str(request.base_url))
    state, state_label = _overall(info)
    return render("settings_about.html", request, show_nav=True, pub=public_info(), info=info,
                  state=state, state_label=state_label)


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(type(value).__name__)


@router.get("/settings/about.json")
async def about_json(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Diagnostics for a bug report: no secret values, admins only."""
    auth = await require_session(request, pool)
    if not auth.scope.is_admin():
        return JSONResponse({"error": "admins only"}, status_code=403)
    info = await admin_info(pool, base_url=str(request.base_url))
    body = {"about": public_info(), **info}
    return Response(json.dumps(body, default=_json_default, indent=2),
                    media_type="application/json")
