"""Admin pages (S4-B / W3): /users (manage users + their tokens) and /audit
(read-only event-log viewer). Both gated to session users with is_admin.

Audit reads the append-only `events` table directly (no ocellio.core import —
same boundary as web/shares._audit), since v2 has no separate activity_log.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.bootstrap import is_reserved_label
from ocellio.auth.csrf import generate_csrf_token, require_csrf_form, set_csrf_cookie
from ocellio.auth.roles import RoleChangeRefused, set_role
from ocellio.auth.scope import AuthContext, Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import (
    create_personal_token,
    create_user,
    deactivate_user,
    list_users,
    revoke_all_personal_tokens,
)
from ocellio.client_ip import real_client_ip
from ocellio.web.actors import user_names
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import gettext as _
from ocellio.web.refusals import refusal_text
from ocellio.web.templates import render

router = APIRouter(tags=["web-admin"])

AUDIT_PAGE = 100
AUDIT_MAX = 500


def _deny_non_admin(auth: AuthContext, request: Request):
    """Return a 403 page if the session user is not an admin, else None."""
    if not auth.scope.is_admin():
        return render("error.html", request, status_code=403, code=403,
                      message=_("Admins only."), show_nav=True)
    return None


def _csrf_render(template: str, request: Request, **ctx):
    token = generate_csrf_token()
    resp = render(template, request, show_nav=True, csrf_token=token, **ctx)
    set_csrf_cookie(resp, token)
    return resp


# ---------------------------------------------------------------------------
# /users — admin
# ---------------------------------------------------------------------------


async def _contexts_and_kinds(conn) -> tuple[list[str], list[str]]:
    contexts = [r["context"] for r in await conn.fetch(
        "SELECT DISTINCT context FROM nodes WHERE status='active' ORDER BY context")]
    kinds = [r["kind"] for r in await conn.fetch(
        "SELECT DISTINCT kind FROM nodes WHERE status='active' AND kind IS NOT NULL ORDER BY kind")]
    return contexts, kinds


@router.get("/users")
async def users_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    async with pool.acquire() as conn:
        users = await list_users(conn)
        contexts, kinds = await _contexts_and_kinds(conn)
    names = {u["id"]: u["name"] for u in users}
    for u in users:
        u["owner_name"] = names.get(u["owner_id"]) if u.get("owner_id") else None
    return _csrf_render("users.html", request, users=users, contexts=contexts,
                        kinds=kinds, current_user_id=auth.user_id)


@router.post("/users")
async def user_create(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                      csrf_token: Annotated[str, Form()] = "",
                      name: Annotated[str, Form()] = "",
                      email: Annotated[str, Form()] = "",
                      role: Annotated[str, Form()] = "user",
                      label: Annotated[str, Form()] = "default",
                      permission: Annotated[str, Form()] = "write",
                      expires_in_days: Annotated[str, Form()] = "",
                      scope_contexts: Annotated[list[str], Form()] = [],
                      scope_kinds: Annotated[list[str], Form()] = []):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/users", status_code=303)
    name = name.strip()
    if not name or permission not in ("read", "write", "admin"):
        set_flash(resp, msg=_("Name and a valid permission are required."))
        return resp
    # Don't hand a non-admin user an admin-scoped token (avoid the role/scope
    # mismatch); admin tokens require the Admin role.
    if permission == "admin" and role != "admin":
        set_flash(resp, msg=_("An admin-scoped token requires the Admin role."))
        return resp
    expires_at = None
    if expires_in_days.strip():
        try:
            expires_at = datetime.now(timezone.utc) + timedelta(
                days=max(1, min(365, int(expires_in_days))))
        except ValueError:
            set_flash(resp, msg=_("Invalid expiry."))
            return resp
    if is_reserved_label(label):
        set_flash(resp, msg=_("That label is reserved for the admin sign-in token."))
        return resp
    scope = Scope(permission=permission, contexts=scope_contexts or None,
                  kinds=scope_kinds or None)
    plaintext = generate_personal_token()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                user = await create_user(conn, name=name, is_admin=(role == "admin"),
                                         email=(email.strip() or None))
                await create_personal_token(conn, user_id=user["id"],
                                            token_hash=hash_token(plaintext), scope=scope,
                                            label=(label or "default")[:100], expires_at=expires_at)
    except asyncpg.UniqueViolationError:
        set_flash(resp, msg=_("A user with that email already exists."))
        return resp
    except InvalidScopeValue:
        # The transaction rolled back, so no token-less user is left behind.
        set_flash(resp, msg=_("Invalid scope: empty context/kind value."))
        return resp
    set_flash(resp, msg=_("User '%(name)s' created — copy the token now (shown once).")
              % {"name": name},
              token=plaintext)
    return resp


@router.post("/users/{user_id}/deactivate")
async def user_deactivate(user_id: str, request: Request,
                          pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                          csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/users", status_code=303)
    if not is_valid_uuid(user_id):
        set_flash(resp, msg=_("User not found."))
        return resp
    if user_id == auth.user_id:
        set_flash(resp, msg=_("You cannot deactivate yourself."))
        return resp
    async with pool.acquire() as conn:
        async with conn.transaction():
            ok = await deactivate_user(conn, user_id)
            if ok:
                # G12: kept without limit — a deactivation switches the
                # person's agents off too (ADR-AO E4).
                await record_auth_event(
                    conn, event_type="user_deactivated", user_id=user_id,
                    actor=auth.actor_id, ip=real_client_ip(request),
                    user_agent=request.headers.get("user-agent"), source="web",
                    detail={"via": "admin"})
    set_flash(resp, msg=_("User deactivated.") if ok
              else _("User not found or already inactive."))
    return resp


@router.post("/users/{user_id}/role")
async def user_role(user_id: str, request: Request,
                    pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                    csrf_token: Annotated[str, Form()] = "",
                    role: Annotated[str, Form()] = ""):
    """AO1 (ADR-AO E5): promote or demote a human. Invariants in auth.roles."""
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/users", status_code=303)
    if role not in ("admin", "user") or not is_valid_uuid(user_id):
        set_flash(resp, msg=_("User not found.") if role in ("admin", "user")
                  else _("Invalid role."))
        return resp
    try:
        async with pool.acquire() as conn:
            changed = await set_role(
                conn, user_id=user_id, make_admin=(role == "admin"),
                changed_by=auth.actor_id, ip=real_client_ip(request),
                user_agent=request.headers.get("user-agent"))
    except RoleChangeRefused as exc:
        set_flash(resp, msg=refusal_text(exc))
        return resp
    set_flash(resp, msg=(_("Role set to %(role)s.") if changed else _("Already %(role)s."))
              % {"role": role})
    return resp


@router.post("/users/{user_id}/reset-token")
async def user_reset_token(user_id: str, request: Request,
                           pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                           csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/users", status_code=303)
    if not is_valid_uuid(user_id):
        set_flash(resp, msg=_("User not found."))
        return resp
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        async with conn.transaction():
            urow = await conn.fetchrow(
                "SELECT id, is_admin FROM users WHERE id=$1::uuid AND is_active=true", user_id)
            if urow is None:
                set_flash(resp, msg=_("User not found."))
                return resp
            last = await conn.fetchrow(
                "SELECT scope_permission, scope_contexts, scope_kinds, created_at, "
                "expires_at FROM personal_tokens WHERE user_id = $1::uuid "
                "ORDER BY (revoked_at IS NULL AND scope_permission <> 'read' "
                "          AND coalesce(cardinality(scope_contexts), 0) = 0 "
                "          AND coalesce(cardinality(scope_kinds), 0) = 0) DESC, "
                "         created_at DESC LIMIT 1", user_id)
            await revoke_all_personal_tokens(conn, user_id)
            scope, expires_at = _reset_frame(last, is_admin=urow["is_admin"])
            await create_personal_token(conn, user_id=user_id,
                                        token_hash=hash_token(plaintext),
                                        scope=scope, label="reset", expires_at=expires_at)
    set_flash(resp, msg=_("Token reset — copy the new token now (shown once)."),
              token=plaintext)
    return resp


def _reset_frame(last, *, is_admin: bool) -> tuple[Scope, datetime | None]:
    """Scope and expiry of a reset token (a48, task 06abd441).

    A reset rotates the credential and never widens what the user holds. The
    fresh token copies permission, contexts, kinds and lifetime of `last`: the
    user's newest non-revoked web token (unrestricted write/admin), so a
    person who also minted an agent token gets their sign-in token back;
    without one, the newest token of any state, so a bot's context-bound token
    stays bound and a revoked web token stays gone. An admin-scoped token
    still needs the Admin role (rule of the /users form). A user without any
    token keeps the old default: admin for an admin, else write, unrestricted.
    """
    if last is None:
        return Scope(permission="admin" if is_admin else "write"), None
    permission = last["scope_permission"]
    if permission == "admin" and not is_admin:
        permission = "write"
    scope = Scope(permission=permission,
                  contexts=list(last["scope_contexts"]) if last["scope_contexts"] else None,
                  kinds=list(last["scope_kinds"]) if last["scope_kinds"] else None)
    expires_at = None
    if last["expires_at"] is not None:
        expires_at = datetime.now(timezone.utc) + (last["expires_at"] - last["created_at"])
    return scope, expires_at


# ---------------------------------------------------------------------------
# /audit — admin, read-only over events
# ---------------------------------------------------------------------------


def _day_bounds(since: str, until: str) -> tuple[datetime | None, datetime | None]:
    def parse(s, end):
        s = s.strip()
        if not s:
            return None
        try:
            d = datetime.fromisoformat(s)
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if len(s) == 10:  # date-only → expand to start/end of day
            d = d.replace(hour=23, minute=59, second=59) if end else d
        return d
    return parse(since, False), parse(until, True)


@router.get("/audit")
async def audit_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    q = request.query_params
    event_type = q.get("event_type") or None
    target = q.get("target") or None
    since_dt, until_dt = _day_bounds(q.get("since", ""), q.get("until", ""))
    try:
        limit = max(1, min(AUDIT_MAX, int(q.get("limit", AUDIT_PAGE))))
    except ValueError:
        limit = AUDIT_PAGE
    try:
        offset = max(0, int(q.get("offset", 0)))
    except ValueError:
        offset = 0

    clauses, params, i = [], [], 1
    for col, val in (("event_type =", event_type), ("target =", target),
                     ("created_at >=", since_dt), ("created_at <=", until_dt)):
        if val is not None:
            clauses.append(f"{col} ${i}")
            params.append(val)
            i += 1
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    async with pool.acquire() as conn:
        total = await conn.fetchval(f"SELECT count(*) FROM events {where}", *params)
        rows = await conn.fetch(
            f"SELECT seq, event_type, target, target_id, context, actor, source, created_at "
            f"FROM events {where} ORDER BY seq DESC LIMIT ${i} OFFSET ${i+1}",
            *params, limit, offset)
        event_types = [r["event_type"] for r in await conn.fetch(
            "SELECT DISTINCT event_type FROM events ORDER BY event_type")]
        # Resolve uuid actors → display names, agents as "<Agent> (<Owner>)"
        # (AO3); others like 'public'/'system' stay raw.
        names = await user_names(conn)

    events = []
    for r in rows:
        d = dict(r)
        d["actor_name"] = names.get(r["actor"], r["actor"])
        d["target_id"] = str(r["target_id"]) if r["target_id"] is not None else None
        events.append(d)
    return _csrf_render("audit.html", request, events=events, event_types=event_types,
                        total=total, limit=limit, offset=offset,
                        filter_event_type=event_type, filter_target=target,
                        filter_since=q.get("since", ""), filter_until=q.get("until", ""),
                        prev_offset=max(0, offset - limit), next_offset=offset + limit,
                        page=(offset // limit) + 1,
                        pages=max(1, (total + limit - 1) // limit))


# ---------------------------------------------------------------------------
# /audit/auth — admin, read-only over auth_events (login / oauth / token / …)
# ---------------------------------------------------------------------------


@router.get("/audit/auth")
async def auth_audit_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    q = request.query_params
    event_type = q.get("event_type") or None
    outcome = q.get("outcome") or None
    try:
        limit = max(1, min(AUDIT_MAX, int(q.get("limit", AUDIT_PAGE))))
    except ValueError:
        limit = AUDIT_PAGE
    try:
        offset = max(0, int(q.get("offset", 0)))
    except ValueError:
        offset = 0

    clauses, params, i = [], [], 1
    for col, val in (("event_type =", event_type), ("outcome =", outcome)):
        if val is not None:
            clauses.append(f"{col} ${i}")
            params.append(val)
            i += 1
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    async with pool.acquire() as conn:
        total = await conn.fetchval(f"SELECT count(*) FROM auth_events {where}", *params)
        rows = await conn.fetch(
            f"SELECT id, event_type, user_id, actor, ip, source, outcome, detail, created_at "
            f"FROM auth_events {where} ORDER BY seq DESC LIMIT ${i} OFFSET ${i+1}",
            *params, limit, offset)
        event_types = [r["event_type"] for r in await conn.fetch(
            "SELECT DISTINCT event_type FROM auth_events ORDER BY event_type")]
        names = await user_names(conn)

    events = []
    for r in rows:
        det = r["detail"]
        events.append({
            "event_type": r["event_type"], "outcome": r["outcome"], "source": r["source"],
            "who": names.get(str(r["user_id"])) or r["actor"] or "—",
            "ip": str(r["ip"]) if r["ip"] else "",
            "detail": json.loads(det) if isinstance(det, str) else (det or {}),
            "created_at": r["created_at"],
        })
    return _csrf_render("auth_audit.html", request, events=events, event_types=event_types,
                        filter_event_type=event_type, filter_outcome=outcome,
                        total=total, limit=limit, offset=offset,
                        prev_offset=max(0, offset - limit), next_offset=offset + limit,
                        page=(offset // limit) + 1,
                        pages=max(1, (total + limit - 1) // limit))
