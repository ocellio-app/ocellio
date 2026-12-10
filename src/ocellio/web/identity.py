"""Self-service identity actions (S4-B / W2): passkeys, sessions, tokens, OAuth
clients. All session-gated (any logged-in human), mutating over AUTH state only
(never the graph). Each state-changing POST is CSRF-protected (form double-submit)
and owner-scoped in SQL. No admin gate — these manage the caller's OWN credentials.

S5-D consolidation: the four former list PAGES now live as sections on a single
settings sub-pages (see settings_page.py). The old GET routes 302-redirect to
the matching anchor; the data-fetch helpers below are exported for that page; the
POSTs stay here and redirect to their settings sub-page WITHOUT an anchor — the page
then loads at the top so the flash and the show-once token box land in the
viewport. A fragment jump would scroll them out of sight, and a reload after a
missed jump would lose the one-shot plaintext token for good.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.auth.auth_events import emit as emit_auth_event
from ocellio.auth.bootstrap import is_reserved_label
from ocellio.auth.csrf import require_csrf_form
from ocellio.auth.oauth_grants import list_granted_clients_for_user, revoke_client_for_user
from ocellio.auth.passkeys import (
    count_passkeys_for_user,
    delete_passkey_for_user,
    list_passkeys_for_user,
)
from ocellio.auth.scope import Scope
from ocellio.auth.scope_canon import InvalidScopeValue
from ocellio.auth.sessions import (
    list_active_sessions,
    resolve_session_row,
    revoke_session_by_id,
)
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import (
    create_personal_token,
    list_personal_tokens_for_user,
    revoke_personal_token,
)
from ocellio.client_ip import real_client_ip
from ocellio.settings import settings
from ocellio.web.deps import get_pool, is_valid_uuid, require_session, set_flash
from ocellio.web.i18n import N_, ngettext
from ocellio.web.i18n import gettext as _

router = APIRouter(tags=["web-identity"])

MAX_TOKEN_EXPIRY_DAYS = 365


# ---------------------------------------------------------------------------
# /passkeys — register (via /auth/passkey/register/*), delete
# ---------------------------------------------------------------------------


async def _passkeys_data(conn: asyncpg.Connection, user_id: str) -> dict:
    """Passkey list + guard flags for the /einstellungen passkeys section."""
    passkeys = await list_passkeys_for_user(conn, user_id)
    return {"passkeys": passkeys, "can_add": len(passkeys) < 3,
            "can_delete": len(passkeys) > 1}


@router.get("/passkeys")
async def passkeys_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    # Session-gated redirect: authenticated → anchor on the consolidated page;
    # unauthenticated → require_session raises RedirectToLogin (login gate intact).
    await require_session(request, pool)
    return RedirectResponse("/settings/sign-in", status_code=302)


@router.post("/passkeys/{credential_id}/delete")
async def passkey_delete(credential_id: str, request: Request,
                         pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    async with pool.acquire() as conn:
        # Last-passkey guard: never let a user lock themselves out.
        if await count_passkeys_for_user(conn, auth.user_id) <= 1:
            resp = RedirectResponse("/settings/sign-in", status_code=303)
            set_flash(resp, msg=_("Cannot remove your last passkey."))
            return resp
        deleted = await delete_passkey_for_user(conn, auth.user_id, credential_id)
    if deleted:
        # a51: removing a passkey used to leave no trace (incident 06ace4e0).
        await emit_auth_event(pool, event_type="passkey_deleted", user_id=auth.user_id,
                              ip=real_client_ip(request),
                              user_agent=request.headers.get("user-agent"), source="web",
                              detail={"credential_id": credential_id[:16],
                                      "via": "einstellungen"})
    resp = RedirectResponse("/settings/sign-in", status_code=303)
    set_flash(resp, msg=_("Passkey removed.") if deleted else _("Passkey not found."))
    return resp


# ---------------------------------------------------------------------------
# /sessions — revoke one (not the current; use logout for that)
# ---------------------------------------------------------------------------


async def _sessions_data(conn: asyncpg.Connection, user_id: str, current_id) -> dict:
    """Active sessions + the current session's id, for the /einstellungen
    sessions section. current_id is resolved by the caller (needs the request/
    cookie), not derivable from a bare connection."""
    sessions = await list_active_sessions(conn, user_id)
    return {"sessions": sessions, "current_id": current_id}


@router.get("/sessions")
async def sessions_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    await require_session(request, pool)
    return RedirectResponse("/settings/sign-in", status_code=302)


@router.post("/sessions/{session_id}/revoke")
async def session_revoke(session_id: str, request: Request,
                         pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         csrf_token: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/sign-in", status_code=303)
    if not is_valid_uuid(session_id):
        set_flash(resp, msg=_("Session not found."))
        return resp
    current = await resolve_session_row(request, pool)
    if current and str(current["id"]) == session_id:
        set_flash(resp, msg=_("Use “Sign out” in the menu to end this session."))
        return resp
    async with pool.acquire() as conn:
        revoked = await revoke_session_by_id(conn, session_id, auth.user_id)
    set_flash(resp, msg=_("Session revoked.") if revoked else _("Session not found."))
    return resp


# ---------------------------------------------------------------------------
# /tokens — list own pt_ tokens, create (scoped), revoke
# ---------------------------------------------------------------------------


async def _distinct_contexts_and_kinds(conn) -> tuple[list[str], list[str]]:
    contexts = [r["context"] for r in await conn.fetch(
        "SELECT DISTINCT context FROM nodes WHERE status='active' ORDER BY context")]
    kinds = [r["kind"] for r in await conn.fetch(
        "SELECT DISTINCT kind FROM nodes WHERE status='active' AND kind IS NOT NULL "
        "ORDER BY kind")]
    return contexts, kinds


def _is_active(tok: dict) -> bool:
    """Same-user VIEW predicate for the /tokens page (not the auth resolver):
    the viewer is always an active user (require_session rejects deactivated
    users), so users.is_active is intentionally omitted here. Do NOT reuse this
    where the owning user could be inactive — use the resolver criteria instead."""
    if tok["revoked_at"] is not None:
        return False
    exp = tok["expires_at"]
    return exp is None or exp > datetime.now(timezone.utc)


def _opens_sign_in(tok: dict) -> bool:
    """True if this token can start a web sign-in — the same test as the token
    login (onboarding.token_login → Scope.opens_web_session)."""
    return Scope(permission=tok["scope_permission"], contexts=tok["scope_contexts"],
                 kinds=tok["scope_kinds"]).opens_web_session()


async def _env_token_id(conn: asyncpg.Connection, user_id: str) -> str | None:
    """Id of the caller's token that OCELLIO_ADMIN_TOKEN signs in with, or None."""
    if not settings.admin_token_hash:
        return None
    tid = await conn.fetchval(
        "SELECT id FROM personal_tokens WHERE user_id = $1::uuid AND token_hash = $2",
        str(user_id), settings.admin_token_hash)
    return str(tid) if tid is not None else None


def _lifetime(tok: dict) -> datetime:
    """When the token stops working; no expiry counts as forever."""
    return tok["expires_at"] or datetime.max.replace(tzinfo=timezone.utc)


def _revoke_block(tok: dict, active: list[dict], env_id: str | None) -> str | None:
    """Why this active token must not be revoked, or None (a50).

    Every web sign-in starts with a token, then the passkey, so revoking the
    wrong token locks the owner out of the web UI (incident 06ad05fd, 2026-10-14):
    - 'env': the admin sign-in that OCELLIO_ADMIN_TOKEN uses — rotated in the
      server environment (auth.bootstrap.sync_admin_login_token), never revoked here;
    - 'last_sign_in': no other active token could start a sign-in;
    - 'longest_sign_in': this sign-in token outlives every other one (no
      expiry counts as forever) — revoking it would lock the owner out as soon
      as the others expire;
    - 'last_active': the last active token at all (v1 guard).
    One function for the page flags and the POST guard, so they never disagree.
    """
    tid = str(tok["id"])
    if tid == env_id:
        return "env"
    if _opens_sign_in(tok):
        others = [t for t in active if str(t["id"]) != tid and _opens_sign_in(t)]
        if not others:
            return "last_sign_in"
        if _lifetime(tok) > max(_lifetime(t) for t in others):
            return "longest_sign_in"
    if len(active) <= 1:
        return "last_active"
    return None


_REVOKE_BLOCK_MSG = {
    "env": N_("This token is the admin sign-in of OCELLIO_ADMIN_TOKEN. Rotate it where "
              "ocellio runs (new value in its environment, restart) — ocellio re-keys "
              "it at startup."),
    "last_sign_in": N_("This is your last sign-in token: every web sign-in starts with "
                    "a token, then your passkey. Create a new write token without "
                       "context or kind limits first."),
    "longest_sign_in": N_("This sign-in token outlives all your others: once they expire, "
                       "you could no longer sign in. Create a write token without "
                          "limits that lasts at least as long first."),
    "last_active": N_("Cannot revoke your last active token."),
}


async def _tokens_data(conn: asyncpg.Connection, user_id: str, *, is_admin: bool) -> dict:
    """Active/inactive tokens + scope choices for the /einstellungen tokens
    section. is_admin gates the mintable-permission list (token self-mint fork:
    a non-admin may not mint an admin-scoped token). Each active token carries
    sign_in / env_bound / revoke_block for the page (a50)."""
    tokens = await list_personal_tokens_for_user(conn, user_id)
    contexts, kinds = await _distinct_contexts_and_kinds(conn)
    active = [t for t in tokens if _is_active(t)]
    inactive = [t for t in tokens if not _is_active(t)]
    env_id = await _env_token_id(conn, user_id)
    for t in active:
        t["sign_in"] = _opens_sign_in(t)
        t["env_bound"] = str(t["id"]) == env_id
        t["revoke_block"] = _revoke_block(t, active, env_id)
    permissions = ["read", "write"] + (["admin"] if is_admin else [])
    return {"active": active, "inactive": inactive, "contexts": contexts,
            "kinds": kinds, "permissions": permissions,
            "env_rotation_note": is_admin and bool(settings.admin_token_hash)}


@router.get("/tokens")
async def tokens_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    await require_session(request, pool)
    return RedirectResponse("/settings/sign-in", status_code=302)


def _token_page(back: str) -> str:
    """Where a token action returns: the settings page it came from (a fixed
    set, never a free URL), Sign-in by default. Script keys live under Agents &
    apps (decision 06b17bf7); "advanced" is what forms sent before."""
    return "/settings/agents" if back in ("agents", "advanced") else "/settings/sign-in"


@router.post("/tokens/create")
async def token_create(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       label: Annotated[str, Form()] = "default",
                       permission: Annotated[str, Form()] = "write",
                       expires_in_days: Annotated[str, Form()] = "",
                       scope_contexts: Annotated[list[str], Form()] = [],
                       scope_kinds: Annotated[list[str], Form()] = [],
                       back: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse(_token_page(back), status_code=303)

    allowed = {"read", "write"} | ({"admin"} if auth.scope.is_admin() else set())
    if permission not in allowed:
        set_flash(resp, msg=_("You may not mint a token with that permission."))
        return resp
    label = (label or "default")[:100]
    if is_reserved_label(label):
        # Reserved: the startup re-key finds the admin sign-in by this label.
        set_flash(resp, msg=_("That label is reserved for the admin sign-in token."))
        return resp

    expires_at = None
    if expires_in_days.strip():
        try:
            days = max(1, min(MAX_TOKEN_EXPIRY_DAYS, int(expires_in_days)))
        except ValueError:
            set_flash(resp, msg=_("Invalid expiry."))
            return resp
        expires_at = datetime.now(timezone.utc) + timedelta(days=days)

    scope = Scope(permission=permission,
                  contexts=scope_contexts or None,
                  kinds=scope_kinds or None)
    plaintext = generate_personal_token()
    try:
        async with pool.acquire() as conn:
            row = await create_personal_token(conn, user_id=auth.user_id,
                                              token_hash=hash_token(plaintext),
                                              scope=scope, label=label,
                                              expires_at=expires_at)
    except InvalidScopeValue:
        # Only a forged form can post a blank checkbox value; refuse visibly.
        set_flash(resp, msg=_("Invalid scope: empty context/kind value."))
        return resp
    await emit_auth_event(pool, event_type="token_issued", user_id=auth.user_id,
                          ip=real_client_ip(request),
                          user_agent=request.headers.get("user-agent"), source="web",
                          detail={"token_id": row["id"], "label": label,
                                  "permission": permission, "via": "einstellungen"})
    # Show-once: the plaintext rides the flash cookie and is rendered exactly
    # once (httpOnly, 30s) — never persisted server-side.
    set_flash(resp, msg=_("Token created — copy it now, it is shown only once."),
              token=plaintext)
    return resp


@router.post("/tokens/{token_id}/revoke")
async def token_revoke(token_id: str, request: Request,
                       pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                       csrf_token: Annotated[str, Form()] = "",
                       back: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse(_token_page(back), status_code=303)
    if not is_valid_uuid(token_id):
        set_flash(resp, msg=_("Token not found."))
        return resp
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Serialize this user's revokes: two parallel POSTs must not both
            # pass the guard and take the last two sign-in tokens. NO KEY UPDATE
            # conflicts with itself but not with the FK KEY SHARE locks of inserts
            # (auth events, sessions, admin reset-token) — no deadlock there.
            await conn.execute(
                "SELECT 1 FROM users WHERE id = $1::uuid FOR NO KEY UPDATE", auth.user_id)
            tokens = await list_personal_tokens_for_user(conn, auth.user_id)
            active = [t for t in tokens if _is_active(t)]
            target = next((t for t in active if str(t["id"]) == token_id), None)
            if target is None:
                set_flash(resp, msg=_("Token not found."))
                return resp
            block = _revoke_block(target, active, await _env_token_id(conn, auth.user_id))
            if block is not None:
                set_flash(resp, msg=_(_REVOKE_BLOCK_MSG[block]))
                return resp
            revoked = await revoke_personal_token(conn, token_id, auth.user_id)
    if revoked:
        await emit_auth_event(pool, event_type="token_revoked", user_id=auth.user_id,
                              ip=real_client_ip(request),
                              user_agent=request.headers.get("user-agent"), source="web",
                              detail={"token_id": token_id, "label": target["label"],
                                      "via": "einstellungen"})
    set_flash(resp, msg=_("Token revoked.") if revoked else _("Token not found."))
    return resp


# ---------------------------------------------------------------------------
# /oauth/clients — self-service: list granted OAuth clients, revoke a client
# ---------------------------------------------------------------------------


async def _clients_data(conn: asyncpg.Connection, user_id: str) -> dict:
    """Granted OAuth clients for the /einstellungen clients section."""
    clients = await list_granted_clients_for_user(conn, user_id)
    return {"clients": clients}


@router.get("/oauth/clients")
async def clients_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    await require_session(request, pool)
    return RedirectResponse("/settings/agents", status_code=302)


@router.post("/oauth/clients/{client_uuid}/revoke")
async def client_revoke(client_uuid: str, request: Request,
                        pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                        csrf_token: Annotated[str, Form()] = "",
                        principal_id: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse("/settings/agents", status_code=303)
    if not is_valid_uuid(client_uuid) or (principal_id and not is_valid_uuid(principal_id)):
        set_flash(resp, msg=_("Client not found."))
        return resp
    async with pool.acquire() as conn:
        n = await revoke_client_for_user(conn, client_uuid, auth.user_id,
                                         principal_id or None)
    set_flash(resp, msg=(ngettext("Revoked access (%(num)s token).",
                                 "Revoked access (%(num)s tokens).", n) % {"num": n})
              if n else _("No active grant for that client."))
    return resp
