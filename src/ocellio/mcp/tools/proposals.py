"""ocellio.mcp.tools.proposals (S3-A) — agent surface for curator proposals.

list_proposals (read): see pending curator proposals within the caller's contexts.
decide_proposal (write): approve (apply via the curator, revertable) or reject a
proposal. A context-scoped token may only decide proposals in its allowed contexts.
Applying goes through ocellio.curator (never core directly).

A proposal whose target nodes the token could not read (get_entity gate:
secret for a non-admin, context or kind outside the scope) is not listed, and
deciding it answers like an unknown id (task 16950805) — otherwise the list
leaks the hidden nodes' ids and titles (rationale), and an approve merges a
node the token cannot even read.
"""
from __future__ import annotations

from collections.abc import Iterable

import asyncpg
from mcp.server.fastmcp import Context, FastMCP

from ocellio.auth.scope import Scope
from ocellio.curator import apply as curator_apply
from ocellio.curator import proposals as curator_proposals
from ocellio.domain.errors import DomainError, PermissionDenied
from ocellio.embed.client import Embedder
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    check_context,
    make_error_result,
    node_visible,
    require_read,
    require_write,
)
from ocellio.mcp.formatting import _coerce
from ocellio.mcp.server import _resolve_auth_from_ctx
from ocellio.mcp.tools.write_gate import proposal_skill_gate


def _view(p: dict) -> dict:
    return {
        "id": str(p["id"]),
        "action_type": p["action_type"],
        "confidence": p["confidence"],
        "rationale": p["rationale"],
        "status": p["status"],
        "proposed_by": p["proposed_by"],
        "target_refs": p["target_refs"],
        # schema proposals (alias/promote) have no target_refs — target_strings
        # (e.g. promote's [scope, name]) is what identifies the target for review.
        "target_strings": p.get("target_strings") or [],
        "context": p["context"],
        "created_at": _coerce(p.get("created_at")),
    }


async def _hidden_refs(pool: asyncpg.Pool, scope: Scope, refs: Iterable[str]) -> set[str]:
    """The ids among *refs* whose node the token could not read. Schema
    proposals (alias/promote) carry no refs and stay admin-gated in apply.
    One query for a whole list page."""
    ids = sorted({str(r) for r in refs})
    if not ids:
        return set()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, kind, context FROM nodes WHERE id = ANY($1::uuid[])", ids)
    return {str(r["id"]) for r in rows
            if not node_visible(scope, r["kind"], r["context"])}


def register(mcp: FastMCP, pool: asyncpg.Pool, embedder: Embedder) -> None:

    @mcp.tool(description=(
        "List pending curator proposals (staged self-improvement actions) for review. "
        "Optionally filter by context. Read scope required; results are limited to the "
        "token's allowed contexts."
    ))
    async def list_proposals(ctx: Context, context: str | None = None,
                             limit: int = 50) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        try:
            require_read(auth.scope)
            if context is not None:
                check_context(auth.scope, context)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))

        limit = max(1, min(limit, 200))
        props = await curator_proposals.list_proposals(
            pool, status="pending", context=context, limit=limit)
        in_context = []
        for p in props:
            try:  # defence in depth: a context-scoped token only sees its contexts
                check_context(auth.scope, p["context"])
            except McpPermissionError:
                continue
            in_context.append(p)
        hidden = await _hidden_refs(
            pool, auth.scope, (r for p in in_context for r in p["target_refs"] or ()))
        visible = [_view(p) for p in in_context
                   if not hidden.intersection(p["target_refs"] or ())]
        return {"proposals": visible, "returned": len(visible)}

    @mcp.tool(description=(
        "Decide a curator proposal: decision='approve' applies it (revertable), "
        "'reject' discards a pending one, or 'revert' undoes an already-applied one "
        "(invalidates the created edge / restores a merge). Write scope required; a "
        "context-scoped token may only decide proposals within its allowed contexts."
    ))
    async def decide_proposal(ctx: Context, proposal_id: str, decision: str) -> dict:
        try:
            auth = await _resolve_auth_from_ctx(ctx, pool)
        except McpAuthError as exc:
            return make_error_result(exc.domain_code, str(exc))
        try:
            require_write(auth.scope)
        except McpPermissionError as exc:
            return make_error_result("permission_denied", str(exc))
        if decision not in ("approve", "reject", "revert"):
            return make_error_result(
                "invalid_input", "decision must be 'approve', 'reject' or 'revert'")
        try:
            prop = await curator_proposals.get_proposal(pool, proposal_id)
        except (ValueError, TypeError):
            return make_error_result("not_found", "proposal not found")
        if prop is None:
            return make_error_result("not_found", "proposal not found")
        # Task 06abbce9: a proposal in a foreign context answers like an
        # unknown id; permission_denied would name its context.
        try:
            check_context(auth.scope, prop["context"])
        except McpPermissionError:
            return make_error_result("not_found", "proposal not found")
        # Task 16950805: a proposal on nodes the token cannot read is not
        # listed for it, so deciding it answers like an unknown id — before
        # the state guard, whose answers would confirm the proposal.
        if await _hidden_refs(pool, auth.scope, prop["target_refs"] or ()):
            return make_error_result("not_found", "proposal not found")

        # State guard per decision: approve/reject act on a pending proposal,
        # revert acts on an already-applied (approved/auto_applied) one.
        if decision in ("approve", "reject") and prop["status"] != "pending":
            return make_error_result("invalid_input", "proposal already decided")
        if decision == "revert" and prop["status"] not in ("approved", "auto_applied"):
            return make_error_result(
                "invalid_input", "only an applied proposal can be reverted")

        if decision in ("approve", "revert"):
            denied = await proposal_skill_gate(pool, auth, prop["target_refs"] or [])
            if denied:
                return denied

        try:
            if decision == "approve":
                result = await curator_apply.apply_proposal(
                    pool, prop, decided_by=auth.user_id,
                    decider_is_admin=auth.scope.is_admin())
            elif decision == "reject":
                result = await curator_apply.reject_proposal(
                    pool, proposal_id, auth.user_id)
            else:  # revert
                result = await curator_apply.revert_proposal(
                    pool, prop, auth.user_id, decider_is_admin=auth.scope.is_admin())
        except PermissionDenied as exc:  # AUTH-3 secret/admin refusal — permanent, not retryable
            return make_error_result("permission_denied", str(exc))
        except (DomainError, NotImplementedError) as exc:
            return make_error_result("apply_failed", str(exc))
        return {"proposal": _view(result)}
