"""Curator proposal review (S3-A): /proposals — admin-gated.

Lists pending curator proposals with their target-node titles and lets an admin
Approve (apply via the curator) or Reject. Applying goes through the curator layer
(ocellio.curator.apply), never core directly — the web package keeps its no-direct-
core/mcp-import boundary. Revert lives on the entity/audit side, not here.
"""
from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ocellio.web.i18n import gettext as _
from ocellio.auth.csrf import generate_csrf_token, require_csrf_form, set_csrf_cookie
from ocellio.auth.scope import AuthContext
from ocellio.curator import apply as curator_apply
from ocellio.curator import proposals as curator_proposals
from ocellio.domain.errors import DomainError
from ocellio.web.deps import (get_pool, is_valid_uuid, normalize_uuid, require_session,
                              set_flash, validate_next)
from ocellio.web.proposal_text import GROUP_INFO, conf_pct, explain
from ocellio.web.pulse_data import _project_index
from ocellio.web.templates import render

router = APIRouter(tags=["web-proposals"])

PROPOSALS_MAX = 200

# Triage group order: the destructive/high-signal types first (merge, promote,
# link), then any other action_type alphabetically. GROUP_INFO supplies the
# German title + consequence line; unknown types fall back to (action_type, "").
_GROUP_ORDER = ("merge", "promote", "link")


def _build_groups(props: list[dict]) -> list[dict]:
    """Group enriched proposals by action_type in the triage order.

    Each group carries GROUP_INFO's title + explanatory line, a counter, and the
    proposals themselves (already enriched with explain/conf_pct/conf_class)."""
    by_type: dict[str, list[dict]] = {}
    for p in props:
        by_type.setdefault(p["action_type"], []).append(p)
    ordered = [t for t in _GROUP_ORDER if t in by_type]
    ordered += sorted(t for t in by_type if t not in _GROUP_ORDER)
    groups = []
    for t in ordered:
        title, explain_line = GROUP_INFO.get(t, (t, ""))
        title, explain_line = (_(title), _(explain_line)) if t in GROUP_INFO else (title, "")
        groups.append({"action_type": t, "title": title, "explain_line": explain_line,
                       "count": len(by_type[t]), "proposals": by_type[t]})
    return groups


def _decide_redirect_target(next_value: str) -> str:
    """Post-decide redirect target: "/pulse" (Task 7) or the historical "/proposals".

    validate_next() rejects anything not starting with a single same-origin "/"
    by returning "/" (deps.py:39 — it never raises). Using that fallback verbatim
    here would send a rejected/off-origin ?next straight to "/" instead of the
    intended default, so an empty next AND a rejected non-empty next both
    normalize to "/proposals" — only a validated same-origin path (i.e. "/pulse"
    from the Task-6 inbox forms) is honoured.
    """
    if not next_value:
        return "/proposals"
    target = validate_next(next_value)
    return target if target != "/" else "/proposals"


def _deny_non_admin(auth: AuthContext, request: Request):
    if not auth.scope.is_admin():
        return render("error.html", request, status_code=403, code=403,
                      message=_("Admins only."), show_nav=True)
    return None


async def project_filter(conn: asyncpg.Connection, raw: str | None) -> dict[str, Any] | None:
    """``?projekt=`` of the triage (acceptance a43, question 2): ``{id, title, members}``
    of an active project; unknown or not a project → None (no filter)."""
    pid = normalize_uuid(raw)
    if pid is None:
        return None
    proj_of, _visible, _projects = await _project_index(conn)
    if pid not in proj_of.titles:
        return None
    return {"id": pid, "title": proj_of.titles[pid],
            "members": {nid for nid, sets in proj_of.sets.items() if pid in sets}}


async def _attach_targets(conn, props: list[dict]) -> None:
    """Resolve each proposal's target_refs → node title/status for display."""
    ids = {UUID(r) for p in props for r in p["target_refs"]}
    titles: dict[str, dict] = {}
    if ids:
        for n in await conn.fetch(
                "SELECT id::text AS id, title, status FROM nodes WHERE id = ANY($1::uuid[])",
                list(ids)):
            titles[n["id"]] = dict(n)
    for p in props:
        p["targets"] = [titles.get(r, {"id": r, "title": "(unknown)", "status": "?"})
                        for r in p["target_refs"]]


@router.get("/proposals")
async def proposals_page(request: Request, pool: Annotated[asyncpg.Pool, Depends(get_pool)]):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    context = request.query_params.get("context") or None
    async with pool.acquire() as conn:
        project = await project_filter(conn, request.query_params.get("projekt"))
    members = project["members"] if project is not None else None

    # The whole point of the triage screen is a SMALL inbox (ADR 2026-08-01):
    # load all pending of the (optional) context up to the cap and group them —
    # no pager. The Bulk endpoint mirrors this cap. The project filter runs in
    # SQL before the cap (Review a43) and counts like the project's card.
    props = await curator_proposals.list_proposals(
        pool, status="pending", context=context, limit=PROPOSALS_MAX, offset=0,
        target_any=members)
    total = await curator_proposals.count_proposals(pool, status="pending", context=context,
                                                    target_any=members)
    async with pool.acquire() as conn:
        await _attach_targets(conn, props)
        contexts = [r["context"] for r in await conn.fetch(
            "SELECT DISTINCT context FROM proposals WHERE status='pending' ORDER BY context")]

    for p in props:
        cp = conf_pct(p)
        p["explain"] = explain(p)
        p["conf_pct"] = cp
        # CSP forbids inline width styles → snap to a 5 %-step width class
        # (.conf-0 … .conf-100) defined in components.css.
        p["conf_class"] = f"conf-{5 * round(cp / 5)}"
    groups = _build_groups(props)
    query = [("context", context)] if context else []
    if project is not None:
        query.append(("projekt", project["id"]))
    back_url = "/proposals" + ("?" + urlencode(query) if query else "")

    token = generate_csrf_token()
    resp = render("proposals.html", request, show_nav=True, csrf_token=token,
                  groups=groups, total=total, contexts=contexts,
                  active_context=context, active_project=project, back_url=back_url)
    set_csrf_cookie(resp, token)
    return resp


@router.post("/proposals/bulk")
async def proposals_bulk(request: Request,
                         pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                         action: Annotated[str, Form()] = "",
                         action_type: Annotated[str, Form()] = "",
                         min_confidence: Annotated[float, Form()] = 0.0,
                         context: Annotated[str, Form()] = "",
                         projekt: Annotated[str, Form()] = "",
                         csrf_token: Annotated[str, Form()] = "",
                         next: Annotated[str, Form()] = ""):
    """Decide a whole action_type group at once (LIMIT 200, confidence ≥ min).

    Admin + CSRF like the single endpoints; every apply/reject goes through the
    curator layer (never core directly). Per-item try/except: a DomainError (or a
    not-yet-implemented action) counts as a failure and never aborts the batch."""
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse(_decide_redirect_target(next), status_code=303)
    if action not in ("approve", "reject") or not action_type:
        set_flash(resp, msg=_("Invalid bulk action."))
        return resp

    # The same applies to the project filter (acceptance a43): otherwise „Alle n
    # annehmen" from the filtered view would decide the group of all projects. A
    # project that is not (or no longer) active — stale tab, archived or
    # merged in the meantime — aborts loudly instead of silently falling back to
    # all projects (review a43).
    members = None
    if projekt:
        async with pool.acquire() as conn:
            project = await project_filter(conn, projekt)
        if project is None:
            set_flash(resp, msg=_("Project not found or no longer active — nothing decided."))
            return resp
        members = project["members"]
    # LIMIT 200 covers the (intentionally small) inbox; filter to the type +
    # confidence in Python. Bulk honours the page's active context and project
    # filters, same as the (non-bulk) listing — hidden form fields carry them.
    props = await curator_proposals.list_proposals(
        pool, status="pending", context=context or None, limit=PROPOSALS_MAX, offset=0,
        target_any=members)
    targets = [p for p in props
               if p["action_type"] == action_type
               and float(p.get("confidence") or 0.0) >= min_confidence]
    ok = fail = 0
    for p in targets:
        try:
            if action == "approve":
                await curator_apply.apply_proposal(
                    pool, p, decided_by=auth.user_id,
                    decider_is_admin=auth.scope.is_admin())
            else:
                await curator_apply.reject_proposal(pool, p["id"], auth.user_id)
            ok += 1
        except (DomainError, NotImplementedError):
            fail += 1
    done = (_("%(ok)s approved, %(fail)s failed.") if action == "approve"
            else _("%(ok)s rejected, %(fail)s failed."))
    set_flash(resp, msg=done % {"ok": ok, "fail": fail})
    return resp


@router.post("/proposals/{proposal_id}/approve")
async def proposal_approve(proposal_id: str, request: Request,
                           pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                           csrf_token: Annotated[str, Form()] = "",
                           next: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse(_decide_redirect_target(next), status_code=303)
    if not is_valid_uuid(proposal_id):
        set_flash(resp, msg=_("Proposal not found."))
        return resp
    prop = await curator_proposals.get_proposal(pool, proposal_id)
    if prop is None or prop["status"] != "pending":
        set_flash(resp, msg=_("Proposal not found or already decided."))
        return resp
    try:
        await curator_apply.apply_proposal(pool, prop, decided_by=auth.user_id,
                                            decider_is_admin=auth.scope.is_admin())
    except (DomainError, NotImplementedError) as exc:
        set_flash(resp, msg=_("Could not apply: %(error)s") % {"error": exc})
        return resp
    set_flash(resp, msg=_("Applied %(type)s proposal.") % {"type": prop["action_type"]})
    return resp


@router.post("/proposals/{proposal_id}/reject")
async def proposal_reject(proposal_id: str, request: Request,
                          pool: Annotated[asyncpg.Pool, Depends(get_pool)],
                          csrf_token: Annotated[str, Form()] = "",
                          next: Annotated[str, Form()] = ""):
    auth = await require_session(request, pool)
    if (deny := _deny_non_admin(auth, request)) is not None:
        return deny
    require_csrf_form(request, csrf_token)
    resp = RedirectResponse(_decide_redirect_target(next), status_code=303)
    if not is_valid_uuid(proposal_id):
        set_flash(resp, msg=_("Proposal not found."))
        return resp
    prop = await curator_proposals.get_proposal(pool, proposal_id)
    if prop is None or prop["status"] != "pending":
        set_flash(resp, msg=_("Proposal not found or already decided."))
        return resp
    try:
        # reject_proposal now guards on status='pending'; a decision that lands in
        # the window between the check above and here raises DomainError instead of
        # clobbering it — surface the same "already decided" flash rather than 500.
        await curator_apply.reject_proposal(pool, proposal_id, auth.user_id)
    except DomainError:
        set_flash(resp, msg=_("Proposal not found or already decided."))
        return resp
    set_flash(resp, msg=_("Proposal rejected."))
    return resp
