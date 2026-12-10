"""
ocellio.auth.oauth_routes — FastAPI APIRouter for OAuth2/PKCE HTTP routes (S2-C-2).

Routes (Part A — register + authorize):
  POST /oauth/register             — DCR (RFC 7591): register a PUBLIC client
  GET  /oauth/authorize            — Consent screen (validate params + session)
  POST /oauth/authorize            — Consent decision (issue auth code or deny)

Routes (Part B — token + revoke + well-known):
  POST /oauth/token                — authorization_code and refresh_token grants
  POST /oauth/revoke               — RFC 7009 token revocation
  GET  /.well-known/oauth-authorization-server  — RFC 8414 server metadata
  GET  /.well-known/oauth-protected-resource    — RFC 9728 resource metadata

Locked auth contracts (from design doc §6 + LOCKED OAUTH CONTRACTS):
- DCR: PUBLIC clients only (token_endpoint_auth_method='none'); no client secrets.
- PKCE: S256 ONLY. 'plain' method rejected at authorize (GET + POST). At token
  endpoint the stored challenge is always an S256 hash; verify_pkce enforces S256.
- redirect_uri: exact-match, timing-safe compare, validated at BOTH authorize and token.
- resource (RFC 8707): must equal base_url/mcp; absent → default applied.
- Authorization codes: one-time, atomic consume (UPDATE...WHERE consumed_at IS NULL
  AND expires_at>now() RETURNING), short TTL.
- scope_permission on auth codes and access tokens: 'read'|'write' only — never
  'admin' (AUTH-1 fix).
- Session dependency: GET/POST /oauth/authorize require an active session cookie.
  In tests the session is fixture-injected (S2-C-3 delivers real WebAuthn login).
- CSRF: double-submit cookie pattern on POST /oauth/authorize.
- Refresh rotation: old or_ token atomically revoked before new pair issued.
- Revoke: always returns 200 (RFC 7009 §2.2 — never leak token existence).
"""
from __future__ import annotations

import hmac
from typing import Annotated
from urllib.parse import urlencode

import asyncpg
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, HttpUrl, field_validator

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.effective import principal_usable
from ocellio.auth.csrf import CSRF_COOKIE, generate_csrf_token, set_csrf_cookie, require_csrf_form
from ocellio.auth.oauth import (
    consume_auth_code,
    create_access_token,
    create_auth_code,
    create_refresh_token,
    register_client,
    rotate_refresh,
)
from ocellio.auth.pkce import verify_pkce
from ocellio.auth.rate_limit import InProcessRateLimiter
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import find_active_session
from ocellio.auth.tokens import hash_token
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.settings import settings as _settings

# Wave 1 #8 (v1 oauth.ts): per-IP throttles on the unauthenticated OAuth
# endpoints. In-process by design, like the login limiter (single worker).
_REGISTER_LIMIT = InProcessRateLimiter(
    _settings.oauth_register_rate_limit, _settings.oauth_register_rate_window)
_TOKEN_LIMIT = InProcessRateLimiter(
    _settings.oauth_token_rate_limit, _settings.oauth_token_rate_window)
_AUTHORIZE_LIMIT = InProcessRateLimiter(
    _settings.oauth_authorize_rate_limit, _settings.oauth_authorize_rate_window)

_RATE_LIMITED = {"error": "too_many_requests"}


def _real_client_ip(request: Request) -> str:
    """Trusted client IP for rate-limit keying — thin wrapper over the shared
    ocellio.client_ip.real_client_ip helper (M1: single source of truth so
    CF-Connecting-IP is preferred and a spoofed X-Forwarded-For cannot forge the
    key). Kept as a module-local name so _over_limit's call site is unchanged."""
    return real_client_ip(request)


def _over_limit(limiter: InProcessRateLimiter, request: Request) -> bool:
    return limiter.hit(rate_key(_real_client_ip(request)))

router = APIRouter(tags=["oauth"])

# The MCP resource path suffix (appended to base_url).
_MCP_SUFFIX = "/mcp"

# Session cookie name
_SESSION_COOKIE = "ocellio_session"


# ---------------------------------------------------------------------------
# Pool dependency (identical pattern to auth/routes.py so tests can override)
# ---------------------------------------------------------------------------


async def get_pool(request: Request) -> asyncpg.Pool:
    """
    Extract the asyncpg pool from app.state.pool.

    Tests override this via app.dependency_overrides[get_pool] to inject the
    testcontainer pool directly.
    """
    return request.app.state.pool  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _base_url(request: Request) -> str:
    """Derive the server base URL from the incoming request."""
    return str(request.base_url).rstrip("/")


def _timing_safe_str_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _validate_redirect_uri(redirect_uri: str, registered: list[str]) -> bool:
    """Timing-safe exact-match check against the registered list."""
    for reg in registered:
        if _timing_safe_str_equal(redirect_uri, reg):
            return True
    return False


async def _resolve_session(pool: asyncpg.Pool, session_token: str | None) -> dict | None:
    """
    Real session resolution via sessions.find_active_session (S2-C-3 contract).

    Delegates to the canonical find_active_session which:
      - Validates the st_ prefix and hashes the token.
      - Performs a single atomic UPDATE … RETURNING (lock-free, AUTH-4: no TOCTOU).
      - Atomically bumps last_active + renews expires_at on each use.
      - Rejects expired (expires_at <= now()) and revoked (revoked_at IS NOT NULL) rows.

    Returns the row dict {id, user_id} or None if the session is absent/invalid.
    """
    if not session_token:
        return None
    async with pool.acquire() as conn:
        return await find_active_session(conn, session_token)


async def _fetch_client_by_client_id(
    pool: asyncpg.Pool, client_id: str
) -> dict | None:
    """Look up an oauth_clients row by the client_id text field."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id::text, client_id, client_name, redirect_uris,
                   grant_types, response_types, token_endpoint_auth_method
              FROM oauth_clients
             WHERE client_id = $1
            """,
            client_id,
        )
    if row is None:
        return None
    d = dict(row)
    for key in ("redirect_uris", "grant_types", "response_types"):
        if d.get(key) is not None:
            d[key] = list(d[key])
    return d


def _error_redirect(redirect_uri: str, error: str, state: str | None = None) -> RedirectResponse:
    """Build a redirect to redirect_uri with error=... (+ optional state)."""
    params: dict[str, str] = {"error": error}
    if state:
        params["state"] = state
    return RedirectResponse(
        url=f"{redirect_uri}?{urlencode(params)}",
        status_code=302,
    )


def _success_redirect(redirect_uri: str, code: str, state: str | None = None) -> RedirectResponse:
    """Build a redirect to redirect_uri with code=... (+ optional state)."""
    params: dict[str, str] = {"code": code}
    if state:
        params["state"] = state
    return RedirectResponse(
        url=f"{redirect_uri}?{urlencode(params)}",
        status_code=302,
    )


# ---------------------------------------------------------------------------
# POST /oauth/register (DCR, RFC 7591)
# ---------------------------------------------------------------------------


def _is_valid_redirect_uri_scheme(uri: str) -> bool:
    """
    Return True if the URI is an acceptable redirect_uri per spec §6.1:
      - https://... (any host/path/port)
      - http://localhost[/...]  (any port/path)
      - http://127.0.0.1[/...]  (any port/path)
    Everything else (http://evil.example, javascript:, data:, ...) is rejected.
    """
    try:
        from urllib.parse import urlparse
        parsed = urlparse(uri)
        if parsed.scheme == "https":
            return bool(parsed.netloc)
        if parsed.scheme == "http":
            host = parsed.hostname  # strips port
            return host in ("localhost", "127.0.0.1")
        return False
    except Exception:
        return False


class RegisterRequest(BaseModel):
    client_name: str
    redirect_uris: list[str]

    model_config = {"extra": "ignore"}

    @field_validator("redirect_uris")
    @classmethod
    def _non_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("redirect_uris must not be empty")
        return v

    @field_validator("redirect_uris")
    @classmethod
    def _valid_schemes(cls, v: list[str]) -> list[str]:
        for uri in v:
            if not _is_valid_redirect_uri_scheme(uri):
                raise ValueError(
                    f"invalid_redirect_uri: '{uri}' must be https:// "
                    "or http://localhost or http://127.0.0.1"
                )
        return v


class RegisterResponse(BaseModel):
    client_id: str
    client_name: str
    redirect_uris: list[str]
    grant_types: list[str]
    response_types: list[str]
    token_endpoint_auth_method: str


@router.post(
    "/oauth/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
)
async def oauth_register(
    body: RegisterRequest,
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
):
    """
    DCR (RFC 7591): register a new PUBLIC OAuth2 client.

    - Only public clients (token_endpoint_auth_method='none') are created.
    - No client_secret is issued.
    - redirect_uris must be non-empty.
    - Rate limited per IP (wave 1 #8): 429 when over.
    """
    if _over_limit(_REGISTER_LIMIT, request):
        return JSONResponse(content=_RATE_LIMITED, status_code=429)
    async with pool.acquire() as conn:
        client = await register_client(
            conn,
            client_name=body.client_name,
            redirect_uris=body.redirect_uris,
        )
    return RegisterResponse(
        client_id=client["client_id"],
        client_name=client["client_name"],
        redirect_uris=client["redirect_uris"],
        grant_types=client["grant_types"],
        response_types=client["response_types"],
        token_endpoint_auth_method=client["token_endpoint_auth_method"],
    )


# ---------------------------------------------------------------------------
# GET /oauth/authorize — consent screen
# ---------------------------------------------------------------------------


@router.get("/oauth/authorize", response_model=None)
async def oauth_authorize_get(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    response_type: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    redirect_uri: str | None = Query(default=None),
    code_challenge: str | None = Query(default=None),
    code_challenge_method: str | None = Query(default=None),
    resource: str | None = Query(default=None),
    state: str | None = Query(default=None),
    scope: str | None = Query(default=None),
):
    """
    OAuth2 /authorize GET — validate request params, check session, serve consent.

    Steps (per spec §6.2):
    1. Validate client_id: unknown → 400 (cannot trust redirect_uri).
    2. Validate redirect_uri (exact-match): mismatch → 400.
    3. Validate response_type=code → error redirect if wrong.
    4. Validate code_challenge_method=S256 → error redirect if plain/absent.
    5. Validate code_challenge presence → 400.
    6. Validate resource → default to base_url/mcp if absent.
    7. Check session cookie → redirect to /login (web shell) if absent.
    8. Render HTML consent form (includes client name).
    """
    if _over_limit(_AUTHORIZE_LIMIT, request):
        return JSONResponse(content=_RATE_LIMITED, status_code=429)
    base = _base_url(request)

    # --- 1. client_id required; look up early so we can trust redirect_uri
    if not client_id:
        raise HTTPException(status_code=400, detail="missing_client_id")

    client = await _fetch_client_by_client_id(pool, client_id)
    if client is None:
        raise HTTPException(status_code=400, detail="unknown_client")

    # --- 2. redirect_uri: required, exact-match against registered list
    if not redirect_uri:
        raise HTTPException(status_code=400, detail="missing_redirect_uri")

    if not _validate_redirect_uri(redirect_uri, client["redirect_uris"]):
        raise HTTPException(status_code=400, detail="redirect_uri_mismatch")

    # After this point we can safely redirect errors to redirect_uri.

    # --- 3. response_type must be 'code'
    if response_type != "code":
        return _error_redirect(redirect_uri, "unsupported_response_type", state)

    # --- 4. PKCE: S256 only
    if code_challenge_method != "S256":
        return _error_redirect(redirect_uri, "invalid_request", state)

    # --- 5. code_challenge required
    if not code_challenge:
        raise HTTPException(status_code=400, detail="missing_code_challenge")

    # --- 6. resource: validate or default to base_url/mcp (FIX B)
    expected_resource = f"{base}{_MCP_SUFFIX}"
    if resource and not _timing_safe_str_equal(resource, expected_resource):
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_target", "error_description": "resource must equal base_url/mcp"},
        )
    effective_resource = resource if resource else expected_resource

    # --- 7. session check
    session_token = request.cookies.get(_SESSION_COOKIE)
    session = await _resolve_session(pool, session_token)
    if session is None:
        from urllib.parse import quote
        # The login page is the web shell's /login (the /auth/* router only has
        # the passkey begin/finish + logout endpoints — /auth/login is a 404).
        # next must be a SAME-ORIGIN path (validate_next rejects absolute URLs),
        # so pass the relative authorize path+query; after passkey login the user
        # is redirected back here, now with a session → consent.
        rel = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        login_url = f"/login?next={quote(rel, safe='')}"
        return RedirectResponse(url=login_url, status_code=302)

    # --- 8. Render the brand-styled, nav-less consent screen.
    # v1 parity: a fixed Allow/Cancel grant — NO scope picker. The grant is
    # always { write, unrestricted } (see POST); tokens are never admin.
    csrf = generate_csrf_token()

    # Lazy imports (request-time → no module-load cycle with the web package).
    from urllib.parse import urlparse

    from ocellio.web.security import apply_security_headers
    from ocellio.web.templates import ASSET_V, app_sheet_links

    from ocellio.auth.oauth_act_as import agent_choices, choice_html
    from ocellio.auth.oauth_consent import (
        host_badge, host_class, redirect_host, skills_html, trust_html,
    )
    from ocellio.web import i18n
    from ocellio.web.i18n import gettext as _

    async with pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT name, locale, is_admin FROM users WHERE id = $1", session["user_id"]
        )
        choices = await agent_choices(conn, session["user_id"])
    user_name = user["name"] if user else None
    # The account language wins over the cookie, like on every web page (task
    # 06b09311); reset once the page is built.
    lang_token = i18n.set_locale(user["locale"]) if user and user["locale"] else None

    def _esc(s: str | None) -> str:
        return (
            (s or "")
            .replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;")
        )

    try:
        redirect_origin = urlparse(redirect_uri).netloc or redirect_uri
    except ValueError:
        redirect_origin = redirect_uri

    cname = _esc(client["client_name"])
    uname = _esc(user_name)
    # AUTH-04: known AI app, app on this computer, or a foreign host (warning
    # + second confirmation inside the form).
    host = redirect_host(redirect_uri)
    hclass = host_class(host)
    # UI text in the request language, built before the f-string (task 06b09311).
    t = {
        "title": _("Allow access"),
        "heading": _("Allow access?"),
        "intro": _("%(client)s wants to access your ocellio knowledge graph.") % {"client": f"<strong>{cname}</strong>"},
        "app": _("Application"),
        "back": _("After you approve, redirects back to"),
        "requested": _("Requested access"),
        "read": _("Read entities and the graph"),
        "write": _("Create, update, link &amp; archive entities"),
        "scope": _("User management, sessions and share links are <strong>out of scope</strong>; "
          "OAuth tokens are never admin."),
        "lifetime": _("Token lifetime"),
        "lifetime_text": _('Access token 1&nbsp;hour · refresh token 30&nbsp;days · revocable any time via '
          '<span class="mono">/oauth/revoke</span> or the settings (Agents).'),
        "allow": _("Allow"),
        "cancel": _("Cancel"),
        "foot": _("Signed in as %(name)s. Tokens are bound to this identity or to the agent you pick.")
        % {"name": f'<strong class="mono">{uname}</strong>'},
    }
    html = f"""<!DOCTYPE html>
<html lang="{i18n.current_locale()}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{t['title']} — {cname}</title>
  <link rel="icon" type="image/svg+xml" href="/assets/{ASSET_V}/favicon.svg">
  {app_sheet_links()}
</head>
<body class="public">
  <main class="consent">
    <img class="consent-mark" src="/assets/{ASSET_V}/ocellio-mark.svg" alt="">
    <p class="consent-eyebrow">ocellio · oauth · consent</p>
    <h1>{t['heading']}</h1>
    <p class="muted">{t['intro']}</p>

    <div class="consent-card">
      <p class="consent-eyebrow">{t['app']}</p>
      <p class="consent-strong">{cname}</p>
      <p class="muted">{t['back']}<br>
        <span class="mono">{_esc(redirect_origin)}</span></p>
      {host_badge(hclass, _)}
    </div>

    <div class="consent-card">
      <p class="consent-eyebrow">{t['requested']}</p>
      <ul class="consent-scope">
        <li>{t['read']}</li>
        <li>{t['write']}</li>
      </ul>
      <p class="muted">{t['scope']}</p>
    </div>

    <div class="consent-card">
      <p class="consent-eyebrow">{t['lifetime']}</p>
      <p class="muted">{t['lifetime_text']}</p>
    </div>

    <form method="POST" action="/oauth/authorize" class="consent-actions">
      <input type="hidden" name="client_id" value="{_esc(client_id)}">
      <input type="hidden" name="redirect_uri" value="{_esc(redirect_uri)}">
      <input type="hidden" name="code_challenge" value="{_esc(code_challenge)}">
      <input type="hidden" name="code_challenge_method" value="S256">
      <input type="hidden" name="resource" value="{_esc(effective_resource)}">
      <input type="hidden" name="state" value="{_esc(state or '')}">
      <input type="hidden" name="csrf_token" id="csrf_token" value="{_esc(csrf)}">
      {choice_html(choices, user_name, _esc)}
      {trust_html(hclass, host, _esc, _)}
      {skills_html(bool(user and user["is_admin"]), _)}
      <button type="submit" name="action" value="allow">{t['allow']}</button>
      <button type="submit" name="action" value="deny" class="btn-ghost" formnovalidate>{t['cancel']}</button>
    </form>
    <p class="muted consent-foot">{t['foot']}</p>
  </main>
</body>
</html>"""
    if lang_token is not None:
        i18n._current.reset(lang_token)
    response = HTMLResponse(content=html, status_code=200)
    apply_security_headers(response)
    # The Allow/Cancel form POSTs to /oauth/authorize, which on Allow responds 302
    # to the client's redirect_uri. Browsers check form-action against EVERY hop
    # of that navigation: a client whose callback redirects on (Cursor:
    # www.cursor.com → its app) was blocked even with the redirect origin
    # allowed ("clicking Allow does nothing", 2026-11-20). Owner decision
    # 2026-11-20 (option 2): this one page carries no form-action limit. Its
    # only form posts to /oauth/authorize; redirect_uri is exact-match
    # validated against the registered client; script-src stays 'self'.
    csp = response.headers.get("Content-Security-Policy", "")
    response.headers["Content-Security-Policy"] = csp.replace("form-action 'self'; ", "")
    set_csrf_cookie(response, csrf)
    return response


# ---------------------------------------------------------------------------
# POST /oauth/authorize — consent decision
# ---------------------------------------------------------------------------


@router.post("/oauth/authorize", response_model=None)
async def oauth_authorize_post(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    action: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form(...),
    resource: str = Form(...),
    csrf_token: str = Form(...),
    state: str | None = Form(default=None),
    act_as: str = Form(default=""),
    trust_host: str = Form(default=""),
    allow_skills: str = Form(default=""),
):
    """
    OAuth2 /authorize POST — process consent decision.

    Steps (per spec §6.3):
    1. Verify CSRF (double-submit: cookie vs. hidden field, timing-safe).
    2. Re-validate client_id + redirect_uri (exact-match).
    3. Validate PKCE method (S256 only).
    4. Re-check session.
    5. On deny: redirect with error=access_denied.
    6. On allow: issue auth code with the FIXED grant (write, unrestricted —
       v1 parity; never admin), redirect with code.
    """
    if _over_limit(_AUTHORIZE_LIMIT, request):
        return JSONResponse(content=_RATE_LIMITED, status_code=429)
    # --- 1. CSRF double-submit check (timing-safe; shared helper)
    require_csrf_form(request, csrf_token)

    # --- 2. Client + redirect_uri validation
    client = await _fetch_client_by_client_id(pool, client_id)
    if client is None:
        raise HTTPException(status_code=400, detail="unknown_client")

    if not _validate_redirect_uri(redirect_uri, client["redirect_uris"]):
        raise HTTPException(status_code=400, detail="redirect_uri_mismatch")

    # --- 2b. resource validation (FIX B): must equal base_url/mcp
    base = _base_url(request)
    expected_resource = f"{base}{_MCP_SUFFIX}"
    if resource and not _timing_safe_str_equal(resource, expected_resource):
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_target", "error_description": "resource must equal base_url/mcp"},
        )

    # --- 3. PKCE method (S256 only)
    if code_challenge_method != "S256":
        raise HTTPException(status_code=400, detail="pkce_plain_rejected")

    # --- 4. Re-check session
    session_token = request.cookies.get(_SESSION_COOKIE)
    session = await _resolve_session(pool, session_token)
    if session is None:
        raise HTTPException(status_code=401, detail="session_required")

    # --- 5. Deny
    if action == "deny":
        await emit_auth_event(pool, event_type="oauth_authorize_deny",
                              user_id=session["user_id"], source="oauth",
                              detail={"client_name": client.get("client_name")})
        return _error_redirect(redirect_uri, "access_denied", state)

    # --- 5b. AUTH-04: a foreign redirect host needs the checkbox naming it.
    # The browser enforces it via `required`; this is the server-side check.
    from ocellio.auth.oauth_consent import host_class, host_confirmed, redirect_host

    host = redirect_host(redirect_uri)
    hclass = host_class(host)
    if not host_confirmed(hclass, host, trust_host):
        raise HTTPException(status_code=400, detail="host_confirmation_required")
    # AUTH-04 part 2: skills and agent bindings only with this tick (default
    # off). The write gate still requires an admin user on top.
    skill_writes = allow_skills == "1"

    # --- 6. Allow: issue auth code with the FIXED grant. v1 parity — there is
    # no scope picker; consent always grants write, unrestricted by context/kind.
    # Hardcoded to 'write' (never admin) makes the AUTH-1 invariant structural
    # rather than validation-dependent. AO4: "act as agent" binds the code to
    # one of the human's own agents (granted_by = human) with the agent's
    # effective scope (≤ write).
    from ocellio.auth.oauth_act_as import resolve_act_as

    async with pool.acquire() as conn:
        code_user, granted_by, scope = await resolve_act_as(
            conn, session["user_id"], act_as.strip() or None)
        plaintext_code, _ = await create_auth_code(
            conn,
            client_id=client["id"],
            user_id=code_user,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            scope=scope,
            resource=resource,
            granted_by=granted_by,
            skill_writes=skill_writes,
        )

    detail = {"client_name": client.get("client_name"),
              "scope": scope.permission, "resource": resource,
              "redirect_host": host, "redirect_host_class": hclass,
              "skill_writes": skill_writes}
    if granted_by:
        detail["act_as"] = code_user
    await emit_auth_event(pool, event_type="oauth_authorize_allow",
                          user_id=session["user_id"], source="oauth",
                          detail=detail)
    return _success_redirect(redirect_uri, plaintext_code, state)


# ---------------------------------------------------------------------------
# GET /.well-known/oauth-authorization-server (RFC 8414)
# ---------------------------------------------------------------------------


@router.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
    """
    RFC 8414 OAuth2 Authorization Server Metadata.

    Required by the MCP Authorization spec so compliant clients can
    auto-discover endpoints without hardcoding.
    NOT openid-configuration — correct per the locked contracts.
    """
    base = _base_url(request)
    return JSONResponse(
        content={
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        }
    )


# ---------------------------------------------------------------------------
# GET /.well-known/oauth-protected-resource (RFC 9728)
# ---------------------------------------------------------------------------


@router.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
    """
    RFC 9728 OAuth2 Protected Resource Metadata.

    Describes the MCP resource and its authorization server.
    """
    base = _base_url(request)
    return JSONResponse(
        content={
            "resource": f"{base}{_MCP_SUFFIX}",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "resource_documentation": f"{base}/docs",
        }
    )


# ---------------------------------------------------------------------------
# POST /oauth/token — authorization_code + refresh_token grants
# ---------------------------------------------------------------------------


@router.post("/oauth/token")
async def oauth_token(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    grant_type: str = Form(...),
    client_id: str | None = Form(default=None),
    code: str | None = Form(default=None),
    redirect_uri: str | None = Form(default=None),
    code_verifier: str | None = Form(default=None),
    resource: str | None = Form(default=None),
    refresh_token: str | None = Form(default=None),
) -> JSONResponse:
    """
    OAuth2 token endpoint — two grants supported:

    authorization_code grant (§6.4):
    1. consume_auth_code: atomic UPDATE...WHERE consumed_at IS NULL AND
       expires_at>now() RETURNING. Zero rows → 400 invalid_grant.
    2. Verify client_id binding (timing-safe).
    3. Verify redirect_uri exact-match (timing-safe, AUTH-4 fix).
    4. Verify PKCE S256: verify_pkce(code_verifier, stored_challenge, 'S256').
    5. Issue ot_ access token + or_ refresh token with scope from auth code.

    refresh_token grant (§6.4):
    1. rotate_refresh: atomically revoke old or_ and issue new ot_+or_.
    2. Returns new access + refresh tokens with same scope.
    """
    if _over_limit(_TOKEN_LIMIT, request):
        return JSONResponse(content=_RATE_LIMITED, status_code=429)
    # --- Dispatch on grant_type
    if grant_type == "authorization_code":
        return await _token_authcode_grant(
            pool, client_id=client_id, code=code,
            redirect_uri=redirect_uri, code_verifier=code_verifier,
            resource=resource,
        )
    elif grant_type == "refresh_token":
        return await _token_refresh_grant(
            pool, client_id=client_id, refresh_token=refresh_token,
            resource=resource,
        )
    else:
        raise HTTPException(
            status_code=400,
            detail={"error": "unsupported_grant_type"},
        )


async def _token_authcode_grant(
    pool: asyncpg.Pool,
    *,
    client_id: str | None,
    code: str | None,
    redirect_uri: str | None,
    code_verifier: str | None,
    resource: str | None,
) -> JSONResponse:
    """Handle authorization_code grant for POST /oauth/token."""
    # 1. Required params
    if not code or not redirect_uri or not code_verifier or not client_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_request", "error_description": "missing required params"},
        )

    # 2. Look up client by client_id text field (client_id in the request is the
    #    text key like "client_xxx", not the UUID primary key).
    client = await _fetch_client_by_client_id(pool, client_id)
    if client is None:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_client", "error_description": "unknown client"},
        )
    client_uuid: str = client["id"]

    # 3–7. Single connection + transaction: consume code + issue tokens atomically (FIX D)
    async with pool.acquire() as conn:
        async with conn.transaction():
            code_row = await consume_auth_code(conn, code)

            if code_row is None:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_grant", "error_description": "code invalid, expired, or already used"},
                )

            # 4. Verify client UUID binding (timing-safe — code_row["client_id"] is a UUID str)
            stored_client_uuid: str = code_row["client_id"]
            if not _timing_safe_str_equal(client_uuid, stored_client_uuid):
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_client", "error_description": "client_id mismatch"},
                )

            # 4b. Verify redirect_uri (timing-safe exact-match — AUTH-4 fix)
            stored_redirect: str = code_row["redirect_uri"]
            if not _timing_safe_str_equal(redirect_uri, stored_redirect):
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_grant", "error_description": "redirect_uri mismatch"},
                )

            # 5. Verify PKCE S256 — verify_pkce raises ValueError on failure
            stored_challenge: str = code_row["code_challenge"]
            try:
                verify_pkce(code_verifier, stored_challenge, "S256")
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_grant", "error_description": str(exc)},
                ) from exc

            # 5b. Verify resource binding (FIX B): if request supplied a resource, it must
            #     match the resource that was bound to the auth code at consent time.
            stored_resource: str = code_row["resource"]
            if resource and not _timing_safe_str_equal(resource, stored_resource):
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_target", "error_description": "resource mismatch"},
                )

            # 6. Build Scope from auth code (AUTH-1 fix: from persisted columns, never defaulted)
            scope = Scope(
                permission=code_row["scope_permission"],
                contexts=list(code_row["scope_contexts"]) if code_row.get("scope_contexts") else None,
                kinds=list(code_row["scope_kinds"]) if code_row.get("scope_kinds") else None,
            )
            user_id: str = code_row["user_id"]
            granted_by = code_row.get("granted_by")
            skill_writes = bool(code_row.get("skill_writes"))   # AUTH-04 consent tick

            # 6b. AO4: the principal (and, for an agent, its owner) must still
            #     be active when the code is exchanged.
            if not await principal_usable(conn, user_id):
                raise HTTPException(
                    status_code=400,
                    detail={"error": "invalid_grant", "error_description": "principal inactive"},
                )

            # 7. Issue ot_ access token + or_ refresh token (scope propagated verbatim)
            at_plaintext, at_row = await create_access_token(
                conn,
                client_id=client_uuid,
                user_id=user_id,
                scope=scope,
                resource=stored_resource,
                granted_by=granted_by,
                skill_writes=skill_writes,
            )
            rt_plaintext, _ = await create_refresh_token(
                conn,
                client_id=client_uuid,
                user_id=user_id,
                scope=scope,
                resource=stored_resource,
                granted_by=granted_by,
                skill_writes=skill_writes,
            )

    await emit_auth_event(pool, event_type="oauth_token_issue", user_id=user_id,
                          source="oauth",
                          detail={"grant": "authorization_code", "scope": scope.permission})
    return JSONResponse(
        content={
            "access_token": at_plaintext,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": rt_plaintext,
            "scope": scope.permission,
        }
    )


async def _token_refresh_grant(
    pool: asyncpg.Pool,
    *,
    client_id: str | None,
    refresh_token: str | None,
    resource: str | None,
) -> JSONResponse:
    """Handle refresh_token grant for POST /oauth/token."""
    if not refresh_token or not client_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_request", "error_description": "missing required params"},
        )

    # Look up the client UUID by client_id text
    client = await _fetch_client_by_client_id(pool, client_id)
    if client is None:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_client", "error_description": "unknown client"},
        )

    # Resolve resource: if absent in request, we pass None but rotate_refresh
    # will still check the stored resource. We need the stored resource to match.
    # If the caller omits resource, use the token's stored resource (pass it as-is).
    # rotate_refresh requires resource to match, so if None we need a fallback.
    # Per spec, resource binding is checked; if caller omits we still validate.
    # We pass the resource from the request if provided, else we look it up below.
    effective_resource = resource

    if effective_resource is None:
        # Look up the resource stored on the refresh token
        rt_hash = hash_token(refresh_token)
        async with pool.acquire() as conn:
            rt_row = await conn.fetchrow(
                "SELECT resource FROM oauth_refresh_tokens "
                "WHERE token_hash=$1 AND revoked_at IS NULL AND expires_at>now()",
                rt_hash,
            )
        if rt_row is None:
            raise HTTPException(
                status_code=400,
                detail={"error": "invalid_grant", "error_description": "refresh token invalid or expired"},
            )
        effective_resource = rt_row["resource"]

    async with pool.acquire() as conn:
        result = await rotate_refresh(
            conn,
            refresh_token=refresh_token,
            client_id=client["id"],
            resource=effective_resource,
        )

    if result is None:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_grant", "error_description": "refresh token invalid, expired, or wrong client/resource"},
        )

    new_at, new_rt, at_row, _ = result

    return JSONResponse(
        content={
            "access_token": new_at,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": new_rt,
            "scope": at_row["scope_permission"],
        }
    )


# ---------------------------------------------------------------------------
# POST /oauth/revoke (RFC 7009)
# ---------------------------------------------------------------------------


@router.post("/oauth/revoke")
async def oauth_revoke(
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
    token: str = Form(...),
    token_type_hint: str | None = Form(default=None),
    client_id: str | None = Form(default=None),
) -> JSONResponse:
    """
    RFC 7009 token revocation endpoint.

    Always returns 200 regardless of whether the token exists or was already
    revoked (RFC 7009 §2.2 — do not leak token existence).

    Sets revoked_at on whichever of oauth_access_tokens / oauth_refresh_tokens
    matches the sha256 of the submitted token.  Uses token_type_hint if
    provided to try that table first; falls back to the other.
    """
    token_hash_val = hash_token(token)

    async with pool.acquire() as conn:
        if token_type_hint == "access_token":
            # Try access token first, then refresh
            await _revoke_access_token(conn, token_hash_val)
            await _revoke_refresh_token(conn, token_hash_val)
        elif token_type_hint == "refresh_token":
            # Try refresh token first, then access
            await _revoke_refresh_token(conn, token_hash_val)
            await _revoke_access_token(conn, token_hash_val)
        else:
            # No hint — try both (order doesn't matter, both UPDATEs are no-ops if not found)
            await _revoke_access_token(conn, token_hash_val)
            await _revoke_refresh_token(conn, token_hash_val)

    return JSONResponse(content={}, status_code=200)


async def _revoke_access_token(conn: asyncpg.Connection, token_hash_val: str) -> None:
    """Set revoked_at on an access token row; no-op if not found."""
    await conn.execute(
        """
        UPDATE oauth_access_tokens
           SET revoked_at = now()
         WHERE token_hash = $1
           AND revoked_at IS NULL
        """,
        token_hash_val,
    )


async def _revoke_refresh_token(conn: asyncpg.Connection, token_hash_val: str) -> None:
    """Set revoked_at on a refresh token row; no-op if not found."""
    await conn.execute(
        """
        UPDATE oauth_refresh_tokens
           SET revoked_at = now()
         WHERE token_hash = $1
           AND revoked_at IS NULL
        """,
        token_hash_val,
    )
