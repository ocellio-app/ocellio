"""Token-login + first-passkey enrollment onboarding (v1 parity, S4 follow-up).

Port of plexus v1 src/routes/auth.ts (binding spec), rebranded:

  POST /login                       Token form login.  Rate-limited (5/10 min
                                    per IP, SHARED budget with passkey login
                                    finish), CSRF-checked, uniform "Sign-in
                                    failed." on every auth failure.  Success
                                    sets 5-minute single-use pending-auth state
                                    and 303s back to /login (which re-renders
                                    in 'enroll' mode while no passkey exists).
                                    A restricted token (context/kind limit or
                                    read) fails the same way: it stays an MCP
                                    credential (a48).
  POST /auth/passkey/enroll/begin   Pending-gated WebAuthn creation options
                                    ('enroll' challenge; first passkey only).
                                    (v1 named this …/enroll/start; ocellio's
                                    register/login routes use 'begin'.)
  POST /auth/passkey/enroll/finish  Pending-gated + CSRF.  Verifies, stores the
                                    passkey, ROTATES the invitation token (all
                                    old personal tokens revoked, fresh
                                    'default' one minted), returns the new
                                    plaintext exactly once, consumes pending,
                                    and does NOT create a session — the user
                                    must sign in again (v1: proves the new
                                    token was saved).

ocellio mapping where v1's TS/SurrealDB details do not apply:
- v1's pending cookie held the raw user id; ocellio keeps the state server-side
  (pending_auth table; the ocellio_pending cookie holds an opaque pa_ token).
- v1's env admin token in the SAME login form maps to OCELLIO_ADMIN_TOKEN_HASH:
  while bootstrap is open it 303s to /bootstrap (v1: __admin_bootstrap__ →
  /bootstrap); once closed it fails uniformly like any other token.
- v1's 'passkey' login mode is ported 1:1: a token POST for a user WITH
  passkeys sets pending-auth and /login re-renders as the passkey-confirm
  page ("Angemeldet als …", auto-trigger). The token alone never yields a
  session; the WebAuthn confirm (auth/webauthn_routes login begin/finish,
  pending-aware) completes it.
- v1's two-stage token lookup falls away: ocellio has no users.token_hash
  legacy fallback (AUTH-2) — personal_tokens is the only path.
- v1's next cookie maps to ocellio's existing ?next= query-param threading.
"""
from __future__ import annotations

import hmac
import json
from typing import Annotated, Any
from urllib.parse import quote

import asyncpg
import webauthn
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from ocellio.auth.effective import may_open_web_session
from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.bootstrap import env_login_armed
from ocellio.auth.csrf import (
    generate_csrf_token,
    require_csrf,
    require_csrf_form,
    set_csrf_cookie,
)
from ocellio.auth.passkeys import (
    consume_challenge,
    count_passkeys_for_user,
    save_challenge,
    store_passkey,
)
from ocellio.auth.pending import (
    PENDING_COOKIE,
    clear_pending_cookie,
    consume_pending,
    create_pending_auth,
    find_active_pending,
    set_pending_cookie,
)
from ocellio.auth.signin_method import PASSKEY_ONLY, stored_method
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import (
    create_personal_token,
    find_active_personal_token_by_hash,
    revoke_all_personal_tokens,
)
# Deliberate private import: token login shares the ONE per-IP login budget
# with passkey login finish (v1 had a single loginLimiter on its login route).
from ocellio.auth.webauthn_routes import (
    _LOGIN_LIMIT,
    _LOGIN_REPORT,
    _b64url_decode,
    _b64url_encode,
    _transports_from_response,
    build_expected_origins,
)
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.settings import settings
from ocellio.web.i18n import gettext as _
from ocellio.web.bootstrap import _admin_has_passkey
from ocellio.web.deps import get_pool, validate_next
from ocellio.web.templates import render

router = APIRouter(tags=["web-onboarding"])

# v1's uniform auth-failure message — deliberately does not reveal whether the
# token is unknown, the user is inactive, or a passkey already exists.
def login_fail() -> str:
    """The uniform failure text, in the request's UI language (task 06b09311)."""
    return _("Sign-in failed.")


def _login_error(request: Request, message: str, status_code: int,
                 next_path: str = "/"):
    """Re-render the login page with an error (v1 re-renders with errorMessage)."""
    token = generate_csrf_token()
    resp = render("login.html", request, status_code=status_code, show_nav=False,
                  next=next_path, csrf_token=token, mode="initial", error=message)
    set_csrf_cookie(resp, token)
    return resp


# ---------------------------------------------------------------------------
# POST /login — token form login (v1 POST /auth/login)
# ---------------------------------------------------------------------------


@router.post("/login")
async def token_login(request: Request,
                      pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                      csrf_token: Annotated[str, Form()] = "",
                      token: Annotated[str, Form()] = "",
                      next_path: Annotated[str, Form(alias="next")] = "/"):
    """Validate a token and set pending-auth (NO session — v1 §1.2).

    Order matches v1: rate limit → CSRF → empty token → admin token →
    personal-token lookup → uniform 401; a48 adds the restricted-scope gate
    after the lookup (same uniform 401). Token entry is the FIRST step of
    EVERY login (v1's three-mode flow): users without a passkey continue to
    'enroll', users with passkeys continue to the 'passkey' confirm mode.
    The admin env token maps to ocellio's /bootstrap while bootstrap is
    still open (v1: admin token → /bootstrap when no admin user exists).
    """
    ip = real_client_ip(request)
    ua = request.headers.get("user-agent")
    nxt = validate_next(next_path)
    if _LOGIN_LIMIT.hit(rate_key(ip)):
        if _LOGIN_REPORT.allow(rate_key(ip)):
            await emit_auth_event(pool, event_type="rate_limit_hit", actor="public",
                                  ip=ip, user_agent=ua, source="web", outcome="failure",
                                  detail={"endpoint": "token_login"})
        return _login_error(
            request, _("Too many attempts. Please try again later."), 429, nxt)

    # v1 re-renders the login page on CSRF failure (auth.ts: 'Invalid CSRF
    # token. Reload the page and try again.', 403) with a FRESH csrf cookie —
    # the common real-world case is a tab left open past the 10-min cookie
    # TTL; one resubmit then succeeds. A raw JSON 403 would dead-end the user.
    try:
        require_csrf_form(request, csrf_token)
    except HTTPException:
        return _login_error(
            request, _("Invalid CSRF token. Reload the page and try again."), 403, nxt)

    token = token.strip()
    if not token:
        return _login_error(request, _("Please enter a token."), 400, nxt)

    # Admin env-token path (v1: PLEXUS_ADMIN_TOKEN in the same form). While
    # bootstrap is open it routes to /bootstrap. Once the admin has a passkey
    # the env token is the emergency key (task 06ad32b8-f988, owner 2026-11-27
    # "emergency key only"): the admin signs in with the passkey button, and the
    # env token starts a sign-in only once after each rotation + redeploy
    # (env_login_armed), then falls THROUGH to the personal-token lookup below
    # (token -> passkey confirm), which disarms it.
    if settings.admin_token_hash and hmac.compare_digest(
            hash_token(token), settings.admin_token_hash):
        async with pool.acquire() as conn:
            bootstrap_open = not await _admin_has_passkey(conn)
            armed = bootstrap_open or await env_login_armed(conn, settings.admin_token_hash)
        if bootstrap_open:
            return RedirectResponse("/bootstrap", status_code=303)
        if not armed:
            await emit_auth_event(pool, event_type="login_failure", actor="public",
                                  ip=ip, user_agent=ua, source="web", outcome="failure",
                                  detail={"method": "token",
                                          "reason": "admin_token_emergency_only"})
            return _login_error(request, _(
                "The admin token is only the emergency key. Sign in with your passkey."),
                401, nxt)

    async with pool.acquire() as conn:
        pt = await find_active_personal_token_by_hash(conn, hash_token(token))

    if pt is None:
        await emit_auth_event(pool, event_type="login_failure", actor="public",
                              ip=ip, user_agent=ua, source="web", outcome="failure",
                              detail={"method": "token",
                                      "reason": "unknown_or_inactive"})
        return _login_error(request, login_fail(), 401, nxt)

    # a48 (task 06abd441): pending-auth leads to the web session, which has no
    # context/kind limit. A restricted token would drop its limit there — via
    # the first-passkey enrollment (rotated to an unrestricted write token) or
    # the passkey confirm — so it never reaches pending-auth.
    scope = Scope(permission=pt["scope_permission"], contexts=pt["scope_contexts"],
                  kinds=pt["scope_kinds"])
    async with pool.acquire() as conn:
        web_ok = await may_open_web_session(conn, pt["user_id"])
    if not web_ok:
        await emit_auth_event(pool, event_type="login_failure", user_id=pt["user_id"],
                              ip=ip, user_agent=ua, source="web", outcome="failure",
                              detail={"method": "token", "reason": "no_web_session"})
        return _login_error(request, login_fail(), 401, nxt)
    if not scope.opens_web_session():
        await emit_auth_event(pool, event_type="login_failure", user_id=pt["user_id"],
                              ip=ip, user_agent=ua, source="web", outcome="failure",
                              detail={"method": "token", "reason": "restricted_token"})
        return _login_error(request, login_fail(), 401, nxt)

    # Task 06b18320 (owner decision 2026-12-08 "passt. go", 2B): an account set
    # to "Passkey only" cannot start a web sign-in with a token, emergency
    # sign-in tokens included. The env admin token stays the emergency key.
    is_env_token = bool(settings.admin_token_hash) and hmac.compare_digest(
        hash_token(token), settings.admin_token_hash)
    if not is_env_token:
        async with pool.acquire() as conn:
            method = await stored_method(conn, pt["user_id"])
        if method == PASSKEY_ONLY:
            await emit_auth_event(pool, event_type="login_failure", user_id=pt["user_id"],
                                  ip=ip, user_agent=ua, source="web", outcome="failure",
                                  detail={"method": "token", "reason": "passkey_only"})
            return _login_error(
                request, _("This account signs in with a passkey only."), 401, nxt)

    async with pool.acquire() as conn:
        pending_token = await create_pending_auth(conn, pt["user_id"])
    await emit_auth_event(pool, event_type="login_success", user_id=pt["user_id"],
                          ip=ip, user_agent=ua, source="web",
                          detail={"method": "token", "stage": "pending"})

    # v1 redirects to GET /auth/login, which re-renders in 'enroll' mode
    # (no passkey yet) or 'passkey' confirm mode (passkeys exist).
    # safe="/" only — see mount.py: '&' inside next must stay encoded.
    target = "/login" if nxt == "/" else "/login?next=" + quote(nxt, safe="/")
    resp = RedirectResponse(target, status_code=303)
    set_pending_cookie(resp, pending_token)
    return resp


# ---------------------------------------------------------------------------
# Pending-auth gate
# ---------------------------------------------------------------------------


async def _require_pending(pool: asyncpg.Pool, request: Request) -> dict[str, Any]:
    """Resolve the ocellio_pending cookie or raise 401 (v1 error codes)."""
    cookie_value = request.cookies.get(PENDING_COOKIE, "")
    async with pool.acquire() as conn:
        pending = await find_active_pending(conn, cookie_value)
    if pending is None:
        raise HTTPException(status_code=401, detail="no_pending_user")
    if not pending["is_active"]:
        raise HTTPException(status_code=401, detail="user_not_found")
    return pending


# ---------------------------------------------------------------------------
# POST /auth/passkey/enroll/begin — v1 POST /auth/passkey/enroll/start
# ---------------------------------------------------------------------------


@router.post("/auth/passkey/enroll/begin")
async def enroll_begin(request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Generate creation options for the pending user's FIRST passkey.

    Pending-gated (no session exists yet — that is the point of onboarding).
    Returns 400 already_enrolled if a passkey appeared meanwhile (v1 enroll
    mode only exists while passkeyCount == 0).
    """
    pending = await _require_pending(pool, request)
    user_id: str = pending["user_id"]

    async with pool.acquire() as conn:
        if await count_passkeys_for_user(conn, user_id) > 0:
            raise HTTPException(status_code=400, detail="already_enrolled")
        user_row = await conn.fetchrow(
            "SELECT email, name FROM users WHERE id = $1::uuid", user_id)
    if user_row is None:
        raise HTTPException(status_code=401, detail="user_not_found")

    # Same RP/selection settings as the session-gated register flow:
    # resident key REQUIRED (not v1's 'preferred') because ocellio's
    # usernameless login needs discoverable credentials.  No
    # exclude_credentials: enrollment is strictly first-passkey-only.
    options = webauthn.generate_registration_options(
        rp_id=settings.rp_id,
        rp_name=settings.rp_name,
        user_name=user_row["email"],
        user_id=user_id.encode(),
        user_display_name=user_row["name"],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )

    async with pool.acquire() as conn:
        await save_challenge(conn, user_id, _b64url_encode(options.challenge),
                             kind="enroll")

    resp = JSONResponse(content=json.loads(webauthn.options_to_json(options)))
    set_csrf_cookie(resp, generate_csrf_token())
    return resp


# ---------------------------------------------------------------------------
# POST /auth/passkey/enroll/finish — v1 POST /auth/passkey/enroll/finish
# ---------------------------------------------------------------------------


@router.post("/auth/passkey/enroll/finish")
async def enroll_finish(request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    """Verify the first passkey, store it, and ROTATE the invitation token.

    v1 §1.3.3: the initial token was a one-time invitation token that may have
    been seen during transfer — all old personal tokens are revoked, a fresh
    'default' one is minted (admin keeps admin scope), and the new plaintext is
    returned exactly once.  NO session is created: the user must sign in again.
    On verification failure only the challenge is consumed — pending and the
    old token stay intact so the user can retry.
    """
    require_csrf(request)
    pending = await _require_pending(pool, request)
    user_id: str = pending["user_id"]
    ip = real_client_ip(request)
    ua = request.headers.get("user-agent")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_request_body")

    response_obj = body.get("response", {})
    client_data_json_b64 = (
        response_obj.get("clientDataJSON") if isinstance(response_obj, dict) else None
    )
    if not client_data_json_b64:
        raise HTTPException(status_code=400, detail="missing_client_data_json")
    try:
        client_data = json.loads(_b64url_decode(client_data_json_b64))
        challenge_from_client = client_data.get("challenge", "")
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_client_data_json")
    if not challenge_from_client:
        raise HTTPException(status_code=400, detail="missing_challenge")

    async with pool.acquire() as conn:
        consumed = await consume_challenge(
            conn, user_id=user_id, purpose="enroll",
            challenge=challenge_from_client)
    if consumed is None:
        raise HTTPException(status_code=400, detail="challenge_invalid_or_expired")

    try:
        verified = webauthn.verify_registration_response(
            credential=body,
            expected_challenge=_b64url_decode(consumed),
            expected_rp_id=settings.rp_id,
            expected_origin=build_expected_origins(settings.rp_origin),
            require_user_verification=True,
        )
    except Exception:
        raise HTTPException(status_code=400, detail="enrollment_failed")

    transports = _transports_from_response(response_obj)
    device_name = (ua or "")[:120] or None
    new_token = generate_personal_token()
    pending_cookie = request.cookies.get(PENDING_COOKIE, "")

    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Single-use gate: the atomic DELETE … RETURNING means a
                # concurrent double-finish cannot store/rotate twice.
                if await consume_pending(conn, pending_cookie) is None:
                    raise HTTPException(status_code=401, detail="no_pending_user")
                if await count_passkeys_for_user(conn, user_id) > 0:
                    raise HTTPException(status_code=400, detail="already_enrolled")
                await store_passkey(
                    conn, user_id=user_id,
                    credential_id=_b64url_encode(verified.credential_id),
                    public_key=verified.credential_public_key,
                    sign_count=verified.sign_count,
                    transports=transports, device_name=device_name)
                # Re-read is_admin INSIDE the transaction (row locked): the
                # pre-transaction pending lookup could be stale if the user
                # was demoted/deactivated mid-request — the rotated token's
                # scope must reflect the committed state.
                is_admin = await conn.fetchval(
                    """SELECT is_admin FROM users
                        WHERE id = $1::uuid AND is_active FOR UPDATE""",
                    user_id)
                if is_admin is None:
                    raise HTTPException(status_code=401, detail="user_not_found")
                # Task 06aca2a7: the rotation never extends a lifetime. The
                # new token ends when the longest-living live token ended
                # (no end if one of them has none); an invitation token valid
                # for 7 days no longer turns into a token without expiry.
                expires_at = await conn.fetchval(
                    """SELECT CASE WHEN bool_or(expires_at IS NULL) THEN NULL
                                   ELSE max(expires_at) END
                         FROM personal_tokens
                        WHERE user_id = $1::uuid AND revoked_at IS NULL
                          AND (expires_at IS NULL OR expires_at > now())""",
                    user_id)
                revoked = await revoke_all_personal_tokens(conn, user_id)
                perm = "admin" if is_admin else "write"
                await create_personal_token(
                    conn, user_id=user_id, token_hash=hash_token(new_token),
                    scope=Scope(permission=perm, contexts=None, kinds=None),
                    label="default", expires_at=expires_at)
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=400, detail="registration_failed")

    await emit_auth_event(pool, event_type="passkey_enrolled", user_id=user_id,
                          ip=ip, user_agent=ua, source="web",
                          detail={"device_name": device_name, "onboarding": True})
    await emit_auth_event(pool, event_type="token_revoked", user_id=user_id,
                          ip=ip, source="web",
                          detail={"reason": "first_enrollment_rotation",
                                  "revoked": revoked})
    await emit_auth_event(pool, event_type="token_issued", user_id=user_id,
                          ip=ip, source="web",
                          detail={"reason": "first_enrollment_rotation",
                                  "label": "default"})

    # v1: do NOT create a session — re-login proves the new token was saved.
    resp = JSONResponse(content={"ok": True, "redirect": "/login",
                                 "newToken": new_token})
    clear_pending_cookie(resp)
    return resp
