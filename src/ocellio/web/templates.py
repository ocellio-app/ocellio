"""Jinja2 renderer for the S4 web shell. Autoescape on (HTML). render()
returns an HTMLResponse with the strict CSP applied and the flash consumed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from ocellio.web import i18n, i18n_js
from ocellio.web.deps import clear_flash, consume_flash
from ocellio.web.kind_palette import ego_initials
from ocellio.web.security import apply_security_headers
from ocellio.web.settings_nav import settings_nav
from ocellio.web.timefmt import fmt_datetime

_TEMPLATES_DIR = Path(__file__).parent / "templates"

# Cache-buster baked into the ASSET PATH (templates use /assets/{{ asset_v }}/x).
# Cloudflare on this zone ignores the query string in its cache key, so a ?v=
# query does NOT bust the cache — but the PATH is always part of the key, so a
# new version = a brand-new path CF has never cached = a guaranteed fresh fetch.
# mount_web() mounts StaticFiles at /assets/<ASSET_V>. Bump on any CSS/JS change.
ASSET_V = "r88-v1-notes"

# The former app.css, split by responsibility (a39). The order keeps the cascade
# identical to the unsplit file, so it is defined once here: base.html and
# shared_entity.html call app_sheet_links() as a Jinja global, the OAuth consent
# page (plain f-string HTML in auth/oauth_routes.py) calls it directly.
# pulse.css (Puls v3, a41), explorer.css (Projekte v3, a43) and knowledge.css
# (Wissen v3, a45) only carry their own classes, so appending them leaves every
# other page's cascade as it was.
APP_SHEETS: tuple[str, ...] = ("tokens.css", "app.css", "auth.css", "graph.css",
                               "entity.css", "pulse.css", "explorer.css", "knowledge.css")


def app_sheet_links(asset_v: str = ASSET_V) -> Markup:
    """<link> tags for APP_SHEETS in cascade order, one per line (2-space <head> indent)."""
    tag = Markup('<link rel="stylesheet" href="/assets/{}/{}">')
    return Markup("\n  ").join(tag.format(asset_v, sheet) for sheet in APP_SHEETS)


_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(["html"]),
    extensions=["jinja2.ext.i18n"],
)
# UI strings go through {{ _("...") }}; the language is per request (web.i18n).
_env.install_gettext_callables(i18n.gettext, i18n.ngettext, newstyle=True)  # type: ignore[attr-defined]
_env.globals["app_sheet_links"] = app_sheet_links


def _dt_filter(value: Any, default: str = "—") -> str:
    """``{{ x | dt("never") }}``: a timestamp as ``TT.MM. HH:MM`` in Berlin
    (web.timefmt), the default when empty. Raw values that are no aware
    timestamp pass through unchanged (never guess a zone)."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return str(value)
    return fmt_datetime(value, now=datetime.now(timezone.utc))


_env.filters["dt"] = _dt_filter
# The ego-graph macro (_ego.html) is imported without context; its kind palette
# comes from kind_palette as a global (a46, F064).
_env.globals["ego_kinds"] = ego_initials()

# Primary-tab / account-group highlight, derived from the request path. The three
# daily tabs are Puls · Wissen · Projekte, plus Graph in the desktop top nav only
# (Puls v3 §4.1, ADR G5); everything operational (settings, admin, help) lives
# under the account menu (highlighted as the "konto" group).
_MANAGE_PREFIXES = ("/einstellungen", "/settings", "/shares", "/tokens", "/passkeys",
                    "/sessions", "/oauth/clients", "/users", "/audit",
                    "/proposals", "/webhooks", "/integrations")


def _active_nav(path: str) -> str:
    if path == "/pulse":
        return "pulse"
    if path.startswith("/entities"):
        return "wissen"
    if path == "/graph":
        return "graph"
    if path == "/projects" or path.startswith("/projects/") or path == "/dashboard":
        return "projekte"
    if path == "/help" or any(path == p or path.startswith(p + "/")
                              for p in _MANAGE_PREFIXES):
        return "konto"
    return "none"


def render(name: str, request: Request, *, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    """Render a template to an HTMLResponse with CSP + consumed flash."""
    flash = consume_flash(request)
    ctx.setdefault("asset_v", ASSET_V)
    ctx.setdefault("ui_lang", i18n.current_locale())
    ctx.setdefault("i18n_v", i18n_js.catalog_version())
    # Expose is_admin to the nav (admin-only links) from the stashed AuthContext,
    # without each handler passing it. Public pages (no session) → False.
    auth = getattr(request.state, "auth", None)
    is_admin = bool(auth and auth.scope.is_admin())
    ctx.setdefault("is_admin", is_admin)
    # Account chip identity (no per-handler threading, no extra query): the
    # human-session scope only carries is_admin, so the chip labels the role.
    ctx.setdefault("account_label", "admin" if is_admin else "member")
    ctx.setdefault("account_initial", "A" if is_admin else "M")
    # Menu A: the signed-in name (loaded with the session, no extra query).
    ctx.setdefault("account_name", getattr(auth, "display_name", None))
    # Which primary tab / nav group is active, for the server-set is-active pill
    # (no `transition: all` client re-render). Derived from the request path so
    # no handler has to thread it; handlers may still override per page.
    ctx.setdefault("active_nav", _active_nav(request.url.path))
    # Sidebar of the settings and admin pages (_settings_layout.html), You and,
    # for admins, Workspace (decision 06b17bf7).
    ctx.setdefault("settings_nav", settings_nav(request.url.path, is_admin))
    # MCP endpoint for the connect snippets (proxy-aware: base_url reflects the
    # forwarded host because the app runs with --forwarded-allow-ips).
    ctx.setdefault("mcp_endpoint", str(request.base_url).rstrip("/") + "/mcp")
    template = _env.get_template(name)
    html = template.render(request=request, flash=flash, **ctx)
    resp = HTMLResponse(content=html, status_code=status_code)
    apply_security_headers(resp)
    if flash is not None:
        clear_flash(resp)
    return resp
