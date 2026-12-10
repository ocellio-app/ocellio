"""Share tokens — dashboard-only, step-up-gated, non-secret, single-entity,
one-time-view. No MCP tool touches shares (exfiltration boundary). S4 §7.

v1 logged share create/revoke/consume to activity_log; v2 has no activity_log,
so this module appends an audit record to the `events` log instead (a direct
INSERT, NOT via ocellio.core — the web package must not import core write
commands; events is the append-only audit log, not a graph mutation).
"""
from __future__ import annotations

import base64
import json
import time
from collections import deque
from datetime import datetime, timezone
from typing import Annotated

import asyncpg
import webauthn
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from webauthn.helpers.structs import (
    PublicKeyCredentialDescriptor,
    UserVerificationRequirement,
)

from ocellio.auth.csrf import (
    generate_csrf_token,
    require_csrf,
    require_csrf_form,
    set_csrf_cookie,
)
from ocellio.auth.passkeys import (
    NonMonotonicSignCountError,
    consume_challenge,
    find_passkey_by_credential_id,
    save_challenge,
    update_sign_count,
)
from ocellio.auth.scope import ScopeError, check_context, is_secret_kind
from ocellio.auth.tokens import _base62_body, hash_token
from ocellio.auth.webauthn_routes import build_expected_origins
from ocellio.client_ip import real_client_ip
from ocellio.domain.ids import new_id
from ocellio.settings import settings
from ocellio.web.timefmt import fmt_datetime
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import gettext as _
from ocellio.web.markdown_render import render_markdown
from ocellio.web.security import apply_security_headers
from ocellio.web.share_formats import (
    CONTENT_TYPES,
    parse_share_format,
    render_shared_entity_json,
    render_shared_entity_markdown,
)
from ocellio.web.templates import render

router = APIRouter(tags=["web-shares"])

STEP_UP_PURPOSE = "stepup:share"
DEFAULT_TTL_SECONDS = 60 * 60  # 60 min (v1 parity)

# In-process per-IP rate limiter for public consume (10/min, v1 parity).
_RATE: dict[str, deque] = {}
_RATE_LIMIT = 10
_RATE_WINDOW = 60.0
_RATE_MAX_KEYS = 4096  # bound the dict; sweep aged-out buckets past this size


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    if len(_RATE) > _RATE_MAX_KEYS:
        # Opportunistic sweep so the dict can't grow unbounded on a public route.
        for k in [k for k, d in _RATE.items() if not d or now - d[-1] > _RATE_WINDOW]:
            _RATE.pop(k, None)
    dq = _RATE.setdefault(ip, deque())
    while dq and now - dq[0] > _RATE_WINDOW:
        dq.popleft()
    if len(dq) >= _RATE_LIMIT:
        return True
    dq.append(now)
    return False


def _err(code: str, status: int, **extra):
    return JSONResponse(content={"error": code, **extra}, status_code=status)


def _client_ip(request: Request) -> str:
    # Trusted client IP for the public per-IP consume limiter and the share
    # audit records (created/revoked/consumed). Delegates to the shared helper
    # (M1): CF-Connecting-IP is preferred (set by Cloudflare, unforgeable), so a
    # client-supplied X-Forwarded-For cannot defeat the per-IP cap or spoof the
    # recorded IP.
    return real_client_ip(request)


def _challenge_from_response(response: dict) -> str | None:
    cdj = response.get("clientDataJSON") if isinstance(response, dict) else None
    if not cdj:
        return None
    pad = "=" * (-len(cdj) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(cdj + pad))
    except Exception:
        return None
    return data.get("challenge") or None


async def _audit(conn: asyncpg.Connection, *, event_type: str, share_id: str,
                 context: str, actor: str, payload: dict) -> None:
    """Append a share-lifecycle event to the append-only `events` log (v1 parity).

    This is an audit record on the exfiltration boundary, not a graph write —
    no node/edge is mutated. Direct INSERT so the web package stays free of any
    ocellio.core import (enforced by test_mount).
    """
    await conn.execute(
        """INSERT INTO events (id, event_type, target, target_id, payload,
                               context, actor, source)
           VALUES ($1, $2, 'share_token', $3::uuid, $4::jsonb, $5, $6, 'web')""",
        new_id(), event_type, share_id, json.dumps(payload),
        context or "unknown", actor)


@router.post("/shares/step-up/begin")
async def step_up_begin(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    require_csrf(request)
    body = await request.json()
    entity_id = body.get("entity_id")
    if not entity_id:
        return _err("missing_entity_id", 400)
    if not is_valid_uuid(entity_id):
        return _err("entity_not_found", 404)
    async with pool.acquire() as conn:
        node = await conn.fetchrow(
            "SELECT id, kind, title, context FROM nodes WHERE id=$1::uuid AND status='active'",
            entity_id)
        if node is None:
            return _err("entity_not_found", 404)
        if is_secret_kind(node["kind"]):
            return _err("entity_not_shareable", 403)
        try:
            check_context(auth.scope, node["context"])
        except ScopeError:
            return _err("scope_context_denied", 403)
        pk_rows = await conn.fetch(
            "SELECT credential_id FROM passkeys WHERE user_id=$1::uuid", auth.user_id)
    if not pk_rows:
        return _err("no_passkeys", 400)

    def _pad(s: str) -> str:
        return s + "=" * (-len(s) % 4)

    allow = [PublicKeyCredentialDescriptor(id=base64.urlsafe_b64decode(_pad(r["credential_id"])))
             for r in pk_rows]
    options = webauthn.generate_authentication_options(
        rp_id=settings.rp_id,
        user_verification=UserVerificationRequirement.REQUIRED,
        allow_credentials=allow or None)
    challenge_b64 = base64.urlsafe_b64encode(options.challenge).rstrip(b"=").decode()
    async with pool.acquire() as conn:
        await save_challenge(conn, auth.user_id, challenge_b64, kind=STEP_UP_PURPOSE)
    # NOTE: do NOT rotate the CSRF cookie here — the JS continues to use the
    # value it already holds for finish (double-submit). Rotating would
    # invalidate the in-flight header/cookie pair.
    resp = JSONResponse(content=json.loads(webauthn.options_to_json(options)))
    return apply_security_headers(resp)


@router.post("/shares/step-up/finish")
async def step_up_finish(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    require_csrf(request)
    body = await request.json()
    entity_id = body.get("entity_id")
    response = body.get("response") or {}
    if not entity_id or not isinstance(response, dict):
        return _err("invalid_request", 400)
    if not is_valid_uuid(entity_id):
        return _err("entity_not_found", 404)
    # The browser posts {entity_id, response: <assertion>}, where the assertion
    # (serializeAssertion in share.js) nests clientDataJSON under its OWN
    # .response — so descend one level. Fall back to the assertion itself for
    # robustness. (verify_authentication_response below still gets the full
    # assertion as `credential`, which is the shape py_webauthn expects.)
    inner = response.get("response") if isinstance(response.get("response"), dict) else response
    challenge = _challenge_from_response(inner)
    if not challenge:
        return _err("missing_challenge", 400)

    async with pool.acquire() as conn:
        node = await conn.fetchrow(
            "SELECT id, kind, context FROM nodes WHERE id=$1::uuid AND status='active'",
            entity_id)
        if node is None:
            return _err("entity_not_found", 404)
        if is_secret_kind(node["kind"]):
            return _err("entity_not_shareable", 403)
        try:
            check_context(auth.scope, node["context"])  # mirror begin (failure-closed)
        except ScopeError:
            return _err("scope_context_denied", 403)
        consumed = await consume_challenge(conn, user_id=auth.user_id,
                                           purpose=STEP_UP_PURPOSE, challenge=challenge)
    if consumed is None:
        return _err("challenge_invalid_or_expired", 400)

    cred_id = response.get("id")
    async with pool.acquire() as conn:
        passkey = await find_passkey_by_credential_id(conn, cred_id)
    if passkey is None or passkey["user_id"] != auth.user_id:
        return _err("unknown_credential", 401)

    pad = consumed + "=" * (-len(consumed) % 4)
    try:
        # MUST verify the bare WebAuthn credential (response), NOT the
        # {entity_id, response} wrapper. Passing `body` here would fail live
        # (the verifier expects clientDataJSON/id at the top level).
        verified = webauthn.verify_authentication_response(
            credential=response, expected_challenge=base64.urlsafe_b64decode(pad),
            expected_rp_id=settings.rp_id,
            expected_origin=build_expected_origins(settings.rp_origin),
            credential_public_key=passkey["public_key"],
            credential_current_sign_count=passkey["sign_count"],
            require_user_verification=True)
    except Exception as exc:
        return _err("step_up_failed", 401, message=str(exc))
    try:
        async with pool.acquire() as conn:
            await update_sign_count(conn, cred_id, verified.new_sign_count)
    except NonMonotonicSignCountError:
        return _err("step_up_failed", 401)

    plaintext = "sh_" + _base62_body(32)
    token_hash = hash_token(plaintext)
    allowed_kinds = [node["kind"]] if node["kind"] else None
    async with pool.acquire() as conn:
        share = await conn.fetchrow(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context,
                                         allowed_kinds, expires_at)
               VALUES ($1,$2::uuid,$3::uuid,$4,$5, now() + ($6 || ' seconds')::interval)
               RETURNING id, expires_at""",
            token_hash, auth.user_id, entity_id, node["context"], allowed_kinds,
            str(DEFAULT_TTL_SECONDS))
        await _audit(conn, event_type="share.created", share_id=str(share["id"]),
                     context=node["context"], actor=auth.user_id,
                     payload={"node_id": entity_id, "ttl_seconds": DEFAULT_TTL_SECONDS,
                              "ip": _client_ip(request),
                              "user_agent": request.headers.get("user-agent")})
    base = str(request.base_url).rstrip("/")
    resp = JSONResponse(content={
        "ok": True,
        "share": {"id": str(share["id"]),
                  "url": f"{base}/share/{plaintext}",
                  "expires_at": share["expires_at"].isoformat()}})
    return apply_security_headers(resp)


@router.post("/shares/{share_id}/revoke")
async def revoke_share(share_id: str, request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    if not is_valid_uuid(share_id):
        resp = RedirectResponse("/shares", status_code=302)
        set_flash(resp, msg=_("Shared link not found."))
        return resp
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, context FROM share_tokens WHERE id=$1::uuid", share_id)
        if row is None:
            resp = RedirectResponse("/shares", status_code=302)
            set_flash(resp, msg=_("Shared link not found."))
            return resp
        if str(row["user_id"]) != auth.user_id and not auth.scope.is_admin():
            return render("error.html", request, status_code=403, code=403,
                          message=_("You can only revoke your own shared links."),
                          show_nav=True)
        await conn.execute(
            "UPDATE share_tokens SET revoked_at=now() WHERE id=$1::uuid AND revoked_at IS NULL",
            share_id)
        await _audit(conn, event_type="share.revoked", share_id=share_id,
                     context=row["context"], actor=auth.user_id,
                     payload={"ip": _client_ip(request),
                              "user_agent": request.headers.get("user-agent")})
    resp = RedirectResponse("/shares", status_code=302)
    set_flash(resp, msg=_("Shared link revoked."))
    return resp


def _fmt_ts(ts) -> str:
    """Same format as every other table (the dt filter, web.timefmt), so the
    columns read alike across the settings pages (spec 2026-07-21 §4)."""
    return fmt_datetime(ts, now=datetime.now(timezone.utc)) if ts is not None else "—"


def _countdown(expires, now) -> str:
    """v1 countdownLabel parity: remaining time until expiry, server-rendered."""
    if expires is None:
        return "permanent"
    minutes = int(max(0.0, (expires - now).total_seconds()) // 60)
    if minutes <= 0:
        return "<1 min"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60}m"


@router.get("/shares")
async def shares_list(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    where = "" if auth.scope.is_admin() else "WHERE st.user_id=$1::uuid"
    params = [] if auth.scope.is_admin() else [auth.user_id]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT st.id, st.node_id, st.expires_at, st.revoked_at, st.consumed_at,
                       st.created_at, st.user_id AS creator, st.consumed_ip, st.consumed_ua,
                       n.title AS entity_title, n.kind AS entity_kind
                  FROM share_tokens st LEFT JOIN nodes n ON n.id = st.node_id
                  {where} ORDER BY st.created_at DESC LIMIT 300""", *params)

    now = datetime.now(timezone.utc)

    def _base(r) -> dict:
        return {"id": str(r["id"]),
                "node_id": str(r["node_id"]) if r["node_id"] else None,
                "entity_title": r["entity_title"], "entity_kind": r["entity_kind"],
                "creator": str(r["creator"]), "created": _fmt_ts(r["created_at"])}

    # Partition into v1's three sections: Active (redeemable), Consumed (with IP/UA
    # audit), Inactive (expired or revoked, never consumed). consumed_at wins.
    active, consumed, inactive = [], [], []
    for r in rows:
        b = _base(r)
        if r["consumed_at"] is not None:
            consumed.append(b | {"consumed": _fmt_ts(r["consumed_at"]),
                                 "ip": r["consumed_ip"] or "—",
                                 "ua": (r["consumed_ua"] or "")[:80]})
        elif r["revoked_at"] is not None or (
                r["expires_at"] is not None and r["expires_at"] <= now):
            reason = (f"revoked {_fmt_ts(r['revoked_at'])}" if r["revoked_at"] is not None
                      else f"expired {_fmt_ts(r['expires_at'])}")
            inactive.append(b | {"reason": reason})
        else:
            active.append(b | {"expires": _countdown(r["expires_at"], now)})

    token = generate_csrf_token()
    resp = render("shares.html", request, show_nav=True, csrf_token=token,
                  active=active, consumed=consumed, inactive=inactive)
    set_csrf_cookie(resp, token)
    return resp


@router.get("/share/{token}")
async def consume_share(token: str, request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    ip = _client_ip(request)
    ua = request.headers.get("user-agent")
    if _rate_limited(ip):
        return render("error.html", request, status_code=429, code=429,
                      message=_("Too many requests — try again in a minute."), show_nav=False)
    if not token.startswith("sh_"):
        return render("error.html", request, status_code=404, code=404,
                      message=_("Invalid share link."), show_nav=False)
    token_hash = hash_token(token)
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT id, node_id, revoked_at, consumed_at, expires_at "
            "FROM share_tokens WHERE token_hash=$1", token_hash)
        if existing is None:
            return render("error.html", request, status_code=404, code=404,
                          message=_("Unknown share link."), show_nav=False)
        # Atomic one-time consume: only flips if still active. Store the redeeming
        # IP/UA on the row (v1 parity — the /shares Consumed section reads them here).
        consumed = await conn.fetchrow(
            """UPDATE share_tokens
                  SET consumed_at=now(), last_used_at=now(), consumed_ip=$2, consumed_ua=$3
                WHERE token_hash=$1 AND revoked_at IS NULL AND consumed_at IS NULL
                  AND (expires_at IS NULL OR expires_at > now())
                RETURNING id, node_id""", token_hash, ip, ua)
        if consumed is None:
            return render("error.html", request, status_code=410, code=410,
                          message=_("This share link is no longer valid."), show_nav=False)
        node = await conn.fetchrow(
            "SELECT id, kind, title, body, properties, context, status, version, "
            "       created_at, updated_at "
            "FROM nodes WHERE id=$1::uuid",
            consumed["node_id"])
        # Negotiate the output format BEFORE the audit write so the audit entry can
        # record whether a human (html), an LLM (md) or a CLI pipeline (json) read it.
        fmt = parse_share_format(request.query_params)
        await _audit(conn, event_type="share.consumed", share_id=str(consumed["id"]),
                     context=(node["context"] if node else "unknown"), actor="public",
                     payload={"node_id": str(consumed["node_id"]), "format": fmt,
                              "ip": ip, "user_agent": ua})
    if node is None:
        return render("error.html", request, status_code=404, code=404,
                      message=_("Entity not found"), show_nav=False)
    if is_secret_kind(node["kind"]):  # drift guard
        return render("error.html", request, status_code=403, code=403,
                      message=_("This entry cannot be shared."), show_nav=False)

    if fmt == "json":
        resp = PlainTextResponse(content=render_shared_entity_json(node),
                                 media_type=CONTENT_TYPES["json"])
        return apply_security_headers(resp)
    if fmt == "md":
        resp = PlainTextResponse(content=render_shared_entity_markdown(node),
                                 media_type=CONTENT_TYPES["md"])
        return apply_security_headers(resp)
    return render("shared_entity.html", request, show_nav=False,
                  body_html=render_markdown(node["body"]),
                  entity={"title": node["title"], "kind": node["kind"],
                          "body": node["body"] or "", "context": node["context"]})
