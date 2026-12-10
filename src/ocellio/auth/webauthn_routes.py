"""
ocellio.auth.webauthn_routes — FastAPI APIRouter for WebAuthn passkey
registration begin+finish (S2-C-3 Task 3).

Routes:
  POST /auth/passkey/register/begin
      Requires active session cookie (user already identified).
      Calls webauthn.generate_registration_options to produce creation options,
      stores a single-use challenge in webauthn_challenges, returns the options
      as JSON.

  POST /auth/passkey/register/finish
      Requires active session cookie.
      Consumes the pending challenge (single-use, atomic DELETE … RETURNING),
      calls webauthn.verify_registration_response (monkeypatched in tests),
      stores the passkey (credential_id, public_key, sign_count, transports)
      bound to the authenticated user.
      Returns {"ok": true}.

Locked auth contracts (S2-C-3):
- Challenges are single-use: stored in webauthn_challenges, atomically consumed
  (DELETE … RETURNING) on finish; expired or unknown challenges → 400.
- Passkey credential_id stored as base64url text; public_key stored as raw bytes.
- sign_count stored as bigint; transports stored as text[].
- Uniform errors: no user-enumeration in error messages.
- No real authenticator needed in tests: verify_registration_response is
  monkeypatched; we test our own storage/challenge-consume logic only.

RP settings (defaults suitable for testing/development):
  rp_id:   derived from the request host (e.g. "testserver", "localhost").
  rp_name: "ocellio"
  origin:  derived from the request (scheme + host).
"""
from __future__ import annotations

import base64
from typing import Any

from typing import Annotated

import asyncpg
import webauthn
from fastapi import APIRouter, Depends, HTTPException, Request, status
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    ResidentKeyRequirement,
    UserVerificationRequirement,
    PublicKeyCredentialDescriptor,
    AuthenticatorTransport,
)

from ocellio.auth.effective import may_open_web_session
from ocellio.auth.passkeys import (
    consume_challenge,
    count_passkeys_for_user,
    find_passkey_by_credential_id,
    save_challenge,
    store_passkey,
    update_sign_count,
    NonMonotonicSignCountError,
)
from ocellio.auth.csrf import generate_csrf_token, set_csrf_cookie, require_csrf
from ocellio.auth.sessions import (
    create_session,
    find_active_session,
    revoke_session,
    set_session_cookie,
    clear_session_cookie,
    COOKIE_NAME,
)
from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.pending import (
    PENDING_COOKIE,
    clear_pending_cookie,
    consume_pending,
    find_active_pending,
)
from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.auth.setup_code import revoke_setup_codes
from ocellio.auth.signin_method import effective_method, set_signin_cookie
from ocellio.client_ip import rate_key, real_client_ip
from ocellio.db.deps import get_pool
from ocellio.settings import settings

router = APIRouter(prefix="/auth", tags=["webauthn"])

# Max passkeys a single user may register (v1 parity). Enforced on register
# begin + finish; the /passkeys page also guards the last-passkey delete.
MAX_PASSKEYS = 3

# In-process login throttle (C6): keyed by client IP, enforced at login finish.
_LOGIN_LIMIT = InProcessRateLimiter(settings.login_rate_limit, settings.login_rate_window)
# Task 06aca2a7: a client hammering while blocked leaves one rate_limit_hit
# per bucket and window, not one row per request.
_LOGIN_REPORT = ReportThrottle(settings.login_rate_window)
# AUTH-06: login/begin is unauthenticated and writes a challenge row. Blocked
# hits are not stored (a flood cannot grow memory) and one audit event per IP
# and window at most (a flood cannot grow auth_events).
_BEGIN_LIMIT = InProcessRateLimiter(settings.passkey_begin_rate_limit,
                                    settings.passkey_begin_rate_window, count_blocked=False)
_BEGIN_REPORT = ReportThrottle(settings.passkey_begin_rate_window)



# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def build_expected_origins(origin: str) -> list[str]:
    """
    Return the list of acceptable WebAuthn origins for the given configured origin.

    Per WebAuthn spec §7.4: if the origin host is localhost or 127.0.0.1, both
    spellings are interoperable (browsers may report either).  Return both so
    tests and local dev work regardless of how the browser spells the origin.
    For all other origins return a single-element list.
    """
    from urllib.parse import urlparse
    parsed = urlparse(origin)
    host = parsed.hostname or ""
    if host in ("localhost", "127.0.0.1"):
        port_suffix = f":{parsed.port}" if parsed.port else ""
        return [
            f"http://localhost{port_suffix}",
            f"http://127.0.0.1{port_suffix}",
        ]
    return [origin]


async def _require_session(pool: asyncpg.Pool, request: Request) -> dict[str, Any]:
    """
    Resolve the session cookie to {id, user_id}.

    Raises HTTP 401 if the session is absent, expired, revoked, or unknown.
    """
    cookie_value = request.cookies.get("ocellio_session")
    if not cookie_value:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="session_required")

    async with pool.acquire() as conn:
        session = await find_active_session(conn, cookie_value)

    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="session_required")

    return session


def _b64url_encode(data: bytes) -> str:
    """URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    """URL-safe base64 decode, adding padding as needed."""
    remainder = len(s) % 4
    if remainder:
        s = s + "=" * (4 - remainder)
    return base64.urlsafe_b64decode(s)


def _transports_from_response(response_obj: Any) -> list[str]:
    """
    Extract transport strings from the authenticator response, if present.

    The response may carry a `transports` list (from getTransports() on the
    browser's AuthenticatorAttestationResponse).  Returns empty list if absent.
    """
    transports_raw = None
    if isinstance(response_obj, dict):
        transports_raw = response_obj.get("transports")
    elif hasattr(response_obj, "transports"):
        transports_raw = response_obj.transports

    if not transports_raw:
        return []

    result: list[str] = []
    for t in transports_raw:
        if isinstance(t, str):
            result.append(t)
        elif hasattr(t, "value"):
            result.append(t.value)
    return result


# ---------------------------------------------------------------------------
# POST /auth/passkey/register/begin
# ---------------------------------------------------------------------------


@router.post("/passkey/register/begin")
async def passkey_register_begin(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
) -> Any:
    """
    Generate WebAuthn registration options for the authenticated user.

    1. Resolve session cookie → user_id.
    2. Look up existing passkeys for exclude_credentials (prevent re-registration).
    3. Generate options via webauthn.generate_registration_options.
    4. Persist the challenge in webauthn_challenges (single-use).
    5. Return the options as JSON.

    Requires: ocellio_session cookie → active session.
    Returns:  PublicKeyCredentialCreationOptions JSON.
    Raises:   401 if session absent/expired/unknown.
    """
    session = await _require_session(pool, request)
    user_id: str = session["user_id"]

    # --- Enforce the max-passkeys cap up front (v1 parity)
    async with pool.acquire() as conn:
        if await count_passkeys_for_user(conn, user_id) >= MAX_PASSKEYS:
            raise HTTPException(status_code=400, detail="max_passkeys")

    rp_id = settings.rp_id

    # --- Look up existing passkeys for exclude_credentials
    exclude_credentials: list[PublicKeyCredentialDescriptor] = []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT credential_id, transports FROM passkeys WHERE user_id = $1::uuid",
            user_id,
        )

    for row in rows:
        raw_id = _b64url_decode(row["credential_id"])
        transports_list: list[AuthenticatorTransport] = []
        if row["transports"]:
            for t in row["transports"]:
                try:
                    transports_list.append(AuthenticatorTransport(t))
                except ValueError:
                    pass
        exclude_credentials.append(
            PublicKeyCredentialDescriptor(id=raw_id, transports=transports_list or None)
        )

    # --- Fetch the user's email for user_name
    async with pool.acquire() as conn:
        user_row = await conn.fetchrow(
            "SELECT email, name FROM users WHERE id = $1::uuid",
            user_id,
        )
    if user_row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="user_not_found")

    user_name: str = user_row["email"]
    user_display_name: str = user_row["name"]
    user_id_bytes: bytes = user_id.encode()  # use the UUID string as user handle bytes

    # --- Generate options
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name=settings.rp_name,
        user_name=user_name,
        user_id=user_id_bytes,
        user_display_name=user_display_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            # REQUIRED (not PREFERRED) so every enrolled passkey is a
            # discoverable/resident credential — usernameless login needs it.
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=exclude_credentials if exclude_credentials else None,
    )

    # --- Persist the challenge (base64url text)
    challenge_b64 = _b64url_encode(options.challenge)
    async with pool.acquire() as conn:
        await save_challenge(conn, user_id, challenge_b64, kind="register")

    # --- Serialize to JSON-compatible dict via the library helper
    options_json_str = webauthn.options_to_json(options)
    import json as _json
    options_dict = _json.loads(options_json_str)

    # --- Set CSRF cookie so the client can echo it back in the finish call
    from fastapi.responses import JSONResponse as _JSONResponse
    resp = _JSONResponse(content=options_dict)
    csrf_token = generate_csrf_token()
    set_csrf_cookie(resp, csrf_token)
    return resp


# ---------------------------------------------------------------------------
# POST /auth/passkey/register/finish
# ---------------------------------------------------------------------------


@router.post("/passkey/register/finish")
async def passkey_register_finish(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
) -> dict[str, Any]:
    """
    Verify a WebAuthn registration response and store the passkey.

    1. Resolve session cookie → user_id.
    2. Parse the credential from the request body.
    3. Extract the challenge from clientDataJSON.
    4. Atomically consume the challenge (DELETE … RETURNING) — rejects
       expired, unknown, or previously consumed challenges.
    5. Call webauthn.verify_registration_response (monkeypatched in tests).
    6. Store the passkey (credential_id, public_key, sign_count, transports)
       bound to the session user.
    7. Return {"ok": true}.

    Raises:
      401 if session absent/expired/unknown.
      403 if CSRF cookie/header absent or mismatched.
      400 if challenge is expired, unknown, or already consumed.
      400 if verify_registration_response raises (real flows; skipped in tests).
    """
    # --- CSRF check (must precede body parsing; reads cookie + X-CSRF-Token header)
    require_csrf(request)

    session = await _require_session(pool, request)
    user_id: str = session["user_id"]

    # --- Parse request body
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_request_body")

    # --- Extract challenge from clientDataJSON for challenge lookup
    response_obj = body.get("response", {})
    client_data_json_b64 = (
        response_obj.get("clientDataJSON") if isinstance(response_obj, dict) else None
    )
    if not client_data_json_b64:
        raise HTTPException(status_code=400, detail="missing_client_data_json")

    try:
        import json as _json
        client_data_bytes = _b64url_decode(client_data_json_b64)
        client_data = _json.loads(client_data_bytes)
        # challenge in clientDataJSON is base64url-encoded
        challenge_from_client = client_data.get("challenge", "")
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_client_data_json")

    if not challenge_from_client:
        raise HTTPException(status_code=400, detail="missing_challenge")

    # --- Atomically consume the challenge (scoped by user_id + purpose)
    async with pool.acquire() as conn:
        consumed = await consume_challenge(
            conn,
            user_id=user_id,
            purpose="register",
            challenge=challenge_from_client,
        )

    if consumed is None:
        raise HTTPException(
            status_code=400,
            detail="challenge_invalid_or_expired",
        )

    # --- Verify the registration response (monkeypatched in tests)
    expected_origins = build_expected_origins(settings.rp_origin)

    try:
        verified = webauthn.verify_registration_response(
            credential=body,
            expected_challenge=_b64url_decode(consumed),
            expected_rp_id=settings.rp_id,
            expected_origin=expected_origins,
            require_user_verification=True,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"registration_verification_failed: {exc}",
        )

    # --- Extract transports from the response (optional)
    transports = _transports_from_response(response_obj)
    # Human-friendly label for the /passkeys page (User-Agent at enrolment).
    device_name = (request.headers.get("user-agent") or "")[:120] or None

    # --- Store the passkey bound to the session user (re-check the cap to close
    # the begin/finish race; v1 enforces on both).
    credential_id_b64 = _b64url_encode(verified.credential_id)

    try:
        async with pool.acquire() as conn:
            if await count_passkeys_for_user(conn, user_id) >= MAX_PASSKEYS:
                raise HTTPException(status_code=400, detail="max_passkeys")
            await store_passkey(
                conn,
                user_id=user_id,
                credential_id=credential_id_b64,
                public_key=verified.credential_public_key,
                sign_count=verified.sign_count,
                transports=transports,
                device_name=device_name,
            )
            # Self-hosting: the first passkey closes the setup (auth.setup_code).
            await revoke_setup_codes(conn)
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=400, detail="registration_failed")

    await emit_auth_event(pool, event_type="passkey_enrolled", user_id=user_id,
                          ip=real_client_ip(request),
                          source="web", detail={"device_name": device_name})
    return {"ok": True}


# ---------------------------------------------------------------------------
# POST /auth/passkey/login/begin
# ---------------------------------------------------------------------------


@router.post("/passkey/login/begin")
async def passkey_login_begin(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
) -> Any:
    """
    Generate WebAuthn authentication options for USERNAMELESS login.

    No session, no email, no token. The authenticator presents its discoverable
    (resident) credentials and the user picks one; the user is resolved from the
    returned credential_id at finish. Therefore:

    1. Generate options with EMPTY allowCredentials and userVerification=required.
    2. Persist the challenge UNBOUND (user_id NULL, purpose='login', single-use).
    3. Return the options as JSON.

    No user enumeration is possible (no identifier is ever supplied).

    v1 'passkey' confirm mode (plexus src/routes/auth.ts auth/start): while a
    valid pending-auth cookie is present (token already accepted), the options
    instead carry allowCredentials for EXACTLY the pending user's passkeys and
    the challenge is saved BOUND to that user — finish then requires the
    asserted credential to belong to them.

    429 when the client IP exceeds the begin budget (AUTH-06).
    """
    ip = real_client_ip(request)
    if _BEGIN_LIMIT.hit(rate_key(ip)):
        if _BEGIN_REPORT.allow(rate_key(ip)):
            await emit_auth_event(pool, event_type="rate_limit_hit", actor="public", ip=ip,
                                  user_agent=request.headers.get("user-agent"), source="web",
                                  outcome="failure", detail={"endpoint": "passkey_login_begin"})
        raise HTTPException(status_code=429, detail="too_many_requests")
    pending = None
    pending_cookie = request.cookies.get(PENDING_COOKIE, "")
    if pending_cookie:
        async with pool.acquire() as conn:
            pending = await find_active_pending(conn, pending_cookie)
        if pending is not None and not pending["is_active"]:
            pending = None

    allow_credentials: list[PublicKeyCredentialDescriptor] | None = None
    challenge_user_id = None
    if pending is not None:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT credential_id, transports FROM passkeys WHERE user_id = $1::uuid",
                pending["user_id"],
            )
        descriptors: list[PublicKeyCredentialDescriptor] = []
        for row in rows:
            transports_list: list[AuthenticatorTransport] = []
            if row["transports"]:
                for t in row["transports"]:
                    try:
                        transports_list.append(AuthenticatorTransport(t))
                    except ValueError:
                        pass
            descriptors.append(PublicKeyCredentialDescriptor(
                id=_b64url_decode(row["credential_id"]),
                transports=transports_list or None,
            ))
        if descriptors:
            allow_credentials = descriptors
            challenge_user_id = pending["user_id"]

    options = webauthn.generate_authentication_options(
        rp_id=settings.rp_id,
        allow_credentials=allow_credentials,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    challenge_b64 = _b64url_encode(options.challenge)
    async with pool.acquire() as conn:
        await save_challenge(conn, challenge_user_id, challenge_b64, kind="login")

    import json as _json
    return _json.loads(webauthn.options_to_json(options))


# ---------------------------------------------------------------------------
# POST /auth/passkey/login/finish
# ---------------------------------------------------------------------------


@router.post("/passkey/login/finish")
async def passkey_login_finish(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
) -> Any:
    """
    Verify a WebAuthn authentication response and issue a new session.

    1. Parse the credential from the request body (id field = credential_id).
    2. Extract the challenge from clientDataJSON.
    3. Look up the passkey by credential_id — unknown → 400 (no user enumeration).
    4. Atomically consume the challenge (DELETE … RETURNING) — rejects expired,
       unknown, or previously consumed challenges.
    5. Call webauthn.verify_authentication_response (monkeypatched in tests).
    6. Enforce monotonic sign_count: new <= stored (when stored>0) → 400.
    7. Update passkey sign_count + last_used_at.
    8. Issue a NEW st_ session token (no session fixation).
    9. Set httpOnly + Secure + SameSite=Strict cookie.
    10. Return {"ok": true}.

    Raises:
      400 if challenge expired/unknown/replayed.
      400 if credential_id unknown (uniform error — no user enumeration).
      400 if sign_count is non-monotonic.
      400 if verify_authentication_response raises.
      429 if the client IP exceeds the login rate limit.
    """
    ip = real_client_ip(request)
    ua = request.headers.get("user-agent")
    if _LOGIN_LIMIT.hit(rate_key(ip)):
        if _LOGIN_REPORT.allow(rate_key(ip)):
            await emit_auth_event(pool, event_type="rate_limit_hit", actor="public", ip=ip,
                                  user_agent=ua, source="web", outcome="failure",
                                  detail={"endpoint": "passkey_login_finish"})
        raise HTTPException(status_code=429, detail="too_many_requests")

    # --- Parse request body
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_request_body")

    # --- Extract credential_id from request (the 'id' field is base64url)
    credential_id_b64 = body.get("id") or body.get("rawId")
    if not credential_id_b64:
        raise HTTPException(status_code=400, detail="missing_credential_id")

    # --- Extract challenge from clientDataJSON
    response_obj = body.get("response", {})
    client_data_json_b64 = (
        response_obj.get("clientDataJSON") if isinstance(response_obj, dict) else None
    )
    if not client_data_json_b64:
        raise HTTPException(status_code=400, detail="missing_client_data_json")

    try:
        import json as _json
        client_data_bytes = _b64url_decode(client_data_json_b64)
        client_data = _json.loads(client_data_bytes)
        challenge_from_client = client_data.get("challenge", "")
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_client_data_json")

    if not challenge_from_client:
        raise HTTPException(status_code=400, detail="missing_challenge")

    # --- Look up passkey by credential_id — uniform error on miss (no user enumeration)
    async with pool.acquire() as conn:
        passkey = await find_passkey_by_credential_id(conn, credential_id_b64)

    if passkey is None:
        await emit_auth_event(pool, event_type="login_failure", actor="public", ip=ip,
                              user_agent=ua, source="web", outcome="failure",
                              detail={"reason": "unknown_credential"})
        raise HTTPException(status_code=400, detail="authentication_failed")

    # --- Atomically consume the 'login' challenge. Usernameless challenges are
    # UNBOUND (user_id NULL; the user is authoritatively the credential owner).
    # v1 'passkey' confirm-mode challenges are BOUND to the pending user
    # (login/begin saved them so) — consume those via the pending cookie and
    # additionally require the asserted credential to belong to that user.
    pending = None
    pending_cookie = request.cookies.get(PENDING_COOKIE, "")
    if pending_cookie:
        async with pool.acquire() as conn:
            pending = await find_active_pending(conn, pending_cookie)

    challenge_bound = False
    async with pool.acquire() as conn:
        consumed = await consume_challenge(
            conn,
            user_id=None,
            purpose="login",
            challenge=challenge_from_client,
        )
        if consumed is None and pending is not None:
            consumed = await consume_challenge(
                conn,
                user_id=pending["user_id"],
                purpose="login",
                challenge=challenge_from_client,
            )
            challenge_bound = consumed is not None

    if consumed is None:
        raise HTTPException(status_code=400, detail="challenge_invalid_or_expired")

    if challenge_bound and str(passkey["user_id"]) != str(pending["user_id"]):
        await emit_auth_event(pool, event_type="login_failure", actor="public", ip=ip,
                              user_agent=ua, source="web", outcome="failure",
                              detail={"reason": "pending_user_mismatch"})
        raise HTTPException(status_code=400, detail="authentication_failed")

    # --- Verify the authentication response (monkeypatched in tests)
    expected_origins = build_expected_origins(settings.rp_origin)

    try:
        verified = webauthn.verify_authentication_response(
            credential=body,
            expected_challenge=_b64url_decode(consumed),
            expected_rp_id=settings.rp_id,
            expected_origin=expected_origins,
            credential_public_key=passkey["public_key"],
            credential_current_sign_count=passkey["sign_count"],
            require_user_verification=True,
        )
    except Exception as exc:
        await emit_auth_event(pool, event_type="login_failure", actor="public", ip=ip,
                              user_agent=ua, source="web", outcome="failure",
                              detail={"reason": "verify_failed"})
        raise HTTPException(
            status_code=400,
            detail=f"authentication_failed: {exc}",
        )

    # --- Enforce monotonic sign_count and update passkey
    try:
        async with pool.acquire() as conn:
            await update_sign_count(conn, credential_id_b64, verified.new_sign_count)
    except NonMonotonicSignCountError:
        raise HTTPException(
            status_code=400,
            detail="authentication_failed",
        )

    # --- Issue a NEW session (no session fixation — always a fresh token)
    user_id: str = passkey["user_id"]
    async with pool.acquire() as conn:
        if not await may_open_web_session(conn, user_id):
            await emit_auth_event(pool, event_type="login_failure", user_id=user_id, ip=ip,
                                  user_agent=ua, source="web", outcome="failure",
                                  detail={"reason": "no_web_session"})
            raise HTTPException(status_code=403, detail="no_web_session")
        session_token = await create_session(conn, user_id, ip=ip, ua=ua)
    await emit_auth_event(pool, event_type="login_success", user_id=user_id, ip=ip,
                          user_agent=ua, source="web")
    await emit_auth_event(pool, event_type="session_created", user_id=user_id, ip=ip,
                          user_agent=ua, source="web")

    # --- Build response and set httpOnly session cookie
    from fastapi.responses import JSONResponse
    response = JSONResponse(content={"ok": True})
    set_session_cookie(response, session_token)
    # Task 06b18320: this browser remembers the account's sign-in method for the
    # login page (no secret in the cookie).
    async with pool.acquire() as conn:
        set_signin_cookie(response, await effective_method(conn, user_id))
    # v1 clears pending-auth at auth finish (clearPendingAuth) — the confirm
    # flow is complete, the pending state must not outlive the login.
    if pending_cookie:
        async with pool.acquire() as conn:
            await consume_pending(conn, pending_cookie)
        clear_pending_cookie(response)
    return response


# ---------------------------------------------------------------------------
# POST /auth/logout
# ---------------------------------------------------------------------------


@router.post("/logout")
async def auth_logout(
    request: Request,
    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
) -> Any:
    """
    Revoke the current session and clear the session cookie.

    1. Enforce CSRF (X-CSRF-Token header must match ocellio_csrf cookie).
    2. Require an active session cookie → revoke the session row.
    3. Clear the ocellio_session cookie.
    4. Return {"ok": true}.

    Raises:
      401 if no session cookie present or session already invalid.
      403 if CSRF check fails.
    """
    # --- CSRF check
    require_csrf(request)

    # --- Require active session
    session = await _require_session(pool, request)
    uid = (session.get("user_id") if isinstance(session, dict)
           else getattr(session, "user_id", None))

    # --- Revoke the session
    cookie_value = request.cookies.get(COOKIE_NAME, "")
    async with pool.acquire() as conn:
        await revoke_session(conn, cookie_value)
    ip = real_client_ip(request)
    await emit_auth_event(pool, event_type="logout", user_id=uid, ip=ip, source="web")
    await emit_auth_event(pool, event_type="session_revoked", user_id=uid, ip=ip, source="web")

    # --- Clear the cookie
    from fastapi.responses import JSONResponse
    response = JSONResponse(content={"ok": True})
    clear_session_cookie(response)
    return response
