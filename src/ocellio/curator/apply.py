"""Apply / reject / revert a curator proposal.

Applying dispatches on action_type to the existing event-sourced core commands.
S3-A implements `merge` (Consolidation); other action_types raise NotImplementedError
until their slice lands. Revert reuses core.revert_event (event-sourced inverse).
"""
import json
from uuid import UUID

import asyncpg

from ocellio.auth.scope import (
    agent_binding_sql, is_admin_user, is_secret_kind, is_skill_kind)
from ocellio.canon.canonical_key import canonical_key
from ocellio.core.edges import create_edge_in_conn
from ocellio.core.merge import merge_nodes
from ocellio.core.revert import revert_event
from ocellio.curator import proposals as _p
from ocellio.domain.errors import InvalidOperation, PermissionDenied
from ocellio.domain.events import CreateEdge


async def _merge_gate(conn: asyncpg.Connection, ends, *, decided_by: str,
                      status: str) -> None:
    """ADR-AZ 06aca125 §5.2 for approving a merge. The structure lock holds
    for every decider, admin users included: a binding moves only by
    update_entity, and a skill never absorbs or feeds a non-skill node. A
    skill-with-skill merge needs an admin user and a human ruling."""
    if any(r["bound"] for r in ends):
        raise InvalidOperation("agent binding cannot be merged; move it with update_entity")
    skills = [is_skill_kind(r["kind"]) for r in ends]
    if not any(skills):
        return
    if not all(skills):
        raise InvalidOperation("cannot merge a skill with a non-skill node")
    if status == "auto_applied":
        raise InvalidOperation(
            "merging skill nodes is admin-confirmed only and can never be auto-applied")
    if not await is_admin_user(conn, decided_by):
        raise PermissionDenied("merging a skill node requires an admin user")


async def _claim_pending(conn: asyncpg.Connection, proposal_id) -> bool:
    """Lock the proposal row and report whether it is still pending. Serializes
    concurrent/retried applies on the SAME proposal so an event-sourced apply runs at
    most once — the link branch otherwise double-inserts an edge under a retried
    approve (the merge branch is only incidentally serialized by its FOR UPDATE node
    locks). A non-pending row means another apply already decided it; the caller then
    returns the current proposal unchanged (idempotent)."""
    status = await conn.fetchval(
        "SELECT status FROM proposals WHERE id = $1 FOR UPDATE",
        UUID(str(proposal_id)))
    return status == "pending"


async def apply_proposal(pool: asyncpg.Pool, proposal: dict, *, decided_by: str,
                         status: str = "approved", decider_is_admin: bool = False) -> dict:
    """Execute a staged proposal and record `status` (approved for human/agent,
    auto_applied for governance). Raises on unknown action_type without deciding,
    so a failed apply leaves the proposal pending. Admin-gated schema actions
    (alias, promote) refuse status='auto_applied' outright — they are confirmed
    by a human admin or not at all.

    `decider_is_admin` gates secret-touching actions: a merge involving a secret
    node requires admin (write tokens cannot otherwise modify secrets — AUTH-3)."""
    action = proposal["action_type"]
    if action == "merge":
        payload = proposal["payload"]
        into_id = UUID(str(payload["into_id"]))
        from_id = UUID(str(payload["from_id"]))
        # ONE transaction: the merge projection, the decision, and the disjointness
        # retract commit together or not at all — no half-applied merge with the
        # proposal still pending (and no stale applied_event_id).
        async with pool.acquire() as conn, conn.transaction():
            if await _claim_pending(conn, proposal["id"]):
                # Endpoints read under the merge's own row locks, so the gates
                # below judge exactly the state the merge rewrites.
                ends = await conn.fetch(
                    f"SELECT kind, {agent_binding_sql()} AS bound FROM nodes "
                    "WHERE id = ANY($1::uuid[]) ORDER BY id FOR UPDATE",
                    [into_id, from_id])
                if not decider_is_admin and any(is_secret_kind(r["kind"]) for r in ends):
                    raise PermissionDenied("merging a secret node requires admin")
                await _merge_gate(conn, ends, decided_by=decided_by, status=status)
                await merge_nodes(pool, into_id=into_id, from_id=from_id,
                                  actor=decided_by, source="curator",
                                  confidence=proposal.get("confidence"), conn=conn)
                # merge_nodes set into_id.last_event_seq to its node_merged event;
                # resolve that exact event (deterministic, not "latest by type").
                ev_id = await conn.fetchval(
                    "SELECT e.id FROM events e JOIN nodes n ON n.last_event_seq = e.seq "
                    "WHERE n.id = $1", into_id)
                await _p.set_decided(pool, proposal["id"], status, decided_by,
                                     applied_event_id=ev_id, conn=conn)
                # Disjointness retract: the pair is merged — a stale pending LINK for it
                # (legacy contradictory row; create_proposal refuses new ones) is moot.
                await _p.reject_pending_for_pair(
                    pool, action_type="link", target_refs=[into_id, from_id],
                    context=proposal["context"], decided_by="system:disjointness", conn=conn)
            # else: already decided by a concurrent/earlier apply — idempotent no-op.
        return await _p.get_proposal(pool, proposal["id"])
    if action == "link":
        payload = proposal["payload"]
        src_id = UUID(str(payload["src_id"]))
        dst_id = UUID(str(payload["dst_id"]))
        label = payload.get("label") or "mentions"
        # ONE transaction (mirror of merge): edge creation, decision, and retract.
        async with pool.acquire() as conn, conn.transaction():
            if await _claim_pending(conn, proposal["id"]):
                rows = await conn.fetch(
                    "SELECT kind, status FROM nodes WHERE id = ANY($1::uuid[])",
                    [src_id, dst_id])
                # Re-check status at apply time: a link proposal approved AFTER an
                # endpoint was merged/archived must NOT anchor a live edge on a
                # tombstone (the edges FK is satisfied by the retained node row).
                # Mirror the merge branch, where merge_nodes raises InvalidOperation
                # on a non-active endpoint.
                if len(rows) < 2 or any(r["status"] != "active" for r in rows):
                    raise InvalidOperation(
                        "linking requires both nodes active; an endpoint was "
                        "merged or archived since the proposal was raised")
                # Mirror the merge secret-guard: an edge would expose a secret node's
                # existence (and its title via the proposal rationale) — admin only.
                if not decider_is_admin and any(is_secret_kind(r["kind"]) for r in rows):
                    raise PermissionDenied("linking a secret node requires admin")
                edge = await create_edge_in_conn(
                    conn, CreateEdge(src_id=src_id, dst_id=dst_id, label=label,
                                     context=proposal["context"]),
                    actor=decided_by, source="curator")
                # The edge_created event is the revert target (revert invalidates the
                # edge). Resolve it from the edge's last_event_seq (deterministic).
                ev_id = await conn.fetchval(
                    "SELECT id FROM events WHERE seq = $1", edge["last_event_seq"])
                await _p.set_decided(pool, proposal["id"], status, decided_by,
                                     applied_event_id=ev_id, conn=conn)
                # Disjointness retract (mirror of the merge branch): the pair is linked —
                # a stale pending MERGE for it must not linger for review.
                await _p.reject_pending_for_pair(
                    pool, action_type="merge", target_refs=[src_id, dst_id],
                    context=proposal["context"], decided_by="system:disjointness", conn=conn)
            # else: already decided by a concurrent/earlier apply — idempotent no-op.
        return await _p.get_proposal(pool, proposal["id"])
    if action == "alias":
        # Schema aliases mutate canon (cross-cutting, not context-scoped) — admin
        # only, which also means NEVER auto-applied (auto_applied = no human ruled).
        # Governance routing 'alias' to auto_apply is a misconfiguration; surface it
        # as a clear error here rather than letting the admin gate below abort every
        # scan pass with a PermissionDenied that reads like an auth bug.
        if status == "auto_applied":
            raise InvalidOperation(
                "alias is admin-confirmed only and can never be auto-applied; "
                "remove 'alias' from auto_apply_thresholds")
        pl = proposal["payload"]
        scope, sf, canon = pl["scope"], pl["surface_form"], pl["canonical"]
        # ADR-AZ 06aca125 §5.2: an alias onto or away from 'skill' would let a
        # later write land a skill under another name (or the reverse) — refused
        # for every decider, before the admin check.
        if scope == "kind" and "skill" in (canonical_key(sf), canonical_key(canon)):
            raise InvalidOperation("skill kind is not aliasable")
        if not decider_is_admin:
            raise PermissionDenied("alias confirmation requires admin")
        # Contexts are the token-scoping boundary — an alias would reroute future
        # writes across scopes (data bleed) and is unrecoverable. Never in v1.
        if scope == "context":
            raise InvalidOperation("context aliases are not auto-mappable in v1")
        sf_key = canonical_key(sf)
        # Redirect the FOLDED-KEY row: resolve_label checks canonical_keys (Layer 1)
        # BEFORE label_aliases (Layer 2), and the variant is already a canonical_keys
        # row, so THIS is the write that conflates the variant (and its case/separator
        # forms) onto the canonical. canon tables are not event-sourced, so the revert
        # pre-state is stashed in the SAME txn — an applied alias can never exist
        # without its undo state (forward-only: existing rows are not migrated).
        async with pool.acquire() as conn:
            async with conn.transaction():
                prev_ck = await conn.fetchval(
                    "SELECT canonical FROM canonical_keys WHERE scope=$1 AND key=$2 FOR UPDATE",
                    scope, sf_key)
                await conn.execute(
                    "INSERT INTO canonical_keys (scope, key, canonical) VALUES ($1,$2,$3) "
                    "ON CONFLICT (scope, key) DO UPDATE SET canonical=EXCLUDED.canonical",
                    scope, sf_key, canon)
                await conn.execute(
                    "UPDATE proposals SET status=$1, decided_at=now(), decided_by=$2, "
                    "payload = payload || $3::jsonb WHERE id=$4",
                    status, decided_by,
                    json.dumps({"prev_alias": {"ck_existed": prev_ck is not None,
                                               "ck_canonical": prev_ck}}),
                    UUID(str(proposal["id"])))
        return await _p.get_proposal(pool, proposal["id"])
    if action == "promote":
        # Registry promotion mutates schema_registry (cross-cutting, not context-
        # scoped) — admin only and never auto-applied, like alias (see above).
        if status == "auto_applied":
            raise InvalidOperation(
                "promote is admin-confirmed only and can never be auto-applied; "
                "remove 'promote' from auto_apply_thresholds")
        if not decider_is_admin:
            raise PermissionDenied("promotion confirmation requires admin")
        pl = proposal["payload"]
        scope, name = pl["scope"], pl["name"]
        # schema_registry is not event-sourced: lock the row, refuse unless it is
        # still 'emerging' (the state the proposal was scanned from), flip it, and
        # stash the revert pre-state in the SAME txn — an applied promotion can
        # never exist without its undo state.
        async with pool.acquire() as conn:
            async with conn.transaction():
                prev = await conn.fetchval(
                    "SELECT status FROM schema_registry WHERE scope=$1 AND name=$2 FOR UPDATE",
                    scope, name)
                if prev != "emerging":
                    raise InvalidOperation(
                        f"registry status for '{name}' ({scope}) is {prev!r}, "
                        "not 'emerging'; refusing to promote")
                await conn.execute(
                    "UPDATE schema_registry SET status='established' "
                    "WHERE scope=$1 AND name=$2", scope, name)
                await conn.execute(
                    "UPDATE proposals SET status=$1, decided_at=now(), decided_by=$2, "
                    "payload = payload || $3::jsonb WHERE id=$4",
                    status, decided_by, json.dumps({"prev_status": prev}),
                    UUID(str(proposal["id"])))
        return await _p.get_proposal(pool, proposal["id"])
    raise NotImplementedError(f"apply not implemented for action_type={action!r}")


async def reject_proposal(pool: asyncpg.Pool, proposal_id, decided_by: str) -> dict:
    # require_pending: refuse to overwrite a proposal that was concurrently
    # auto-applied/approved (the bulk loop has no per-item recheck) — raises
    # DomainError, which the web/MCP surfaces already catch and count as a failure.
    await _p.set_decided(pool, proposal_id, "rejected", decided_by, require_pending=True)
    return await _p.get_proposal(pool, proposal_id)


async def revert_proposal(pool: asyncpg.Pool, proposal: dict, actor: str,
                          *, decider_is_admin: bool = False) -> dict:
    """Undo an applied proposal by reverting its event (core.revert_event). Only
    valid for applied proposals whose applied event is still the target's latest
    (core enforces latest-only); otherwise the core InvalidOperation surfaces.

    `decider_is_admin` upholds AUTH-3 symmetry with apply: mutating a secret node
    is admin-only, so reverting a proposal that touches a secret requires admin.
    Reverting a merge that touches a skill or an agent binding needs an admin
    user, whoever decides (ADR-AZ 06aca125 §5.2 step 3)."""
    if proposal["status"] not in ("approved", "auto_applied"):
        raise InvalidOperation(f"cannot revert a {proposal['status']} proposal")
    if proposal["action_type"] == "alias":
        return await _revert_alias(pool, proposal, actor, decider_is_admin=decider_is_admin)
    if proposal["action_type"] == "promote":
        return await _revert_promote(pool, proposal, actor, decider_is_admin=decider_is_admin)
    ev = proposal["payload"].get("applied_event_id")
    if not ev:
        raise InvalidOperation("proposal has no applied_event_id to revert")
    refs = list(proposal.get("target_refs") or [])
    if not refs:  # fall back to payload-derived ids (authoritative, like apply)
        pl = proposal.get("payload") or {}
        refs = [pl[k] for k in ("into_id", "from_id", "src_id", "dst_id") if pl.get(k)]
    ends = []
    if refs:
        async with pool.acquire() as conn:
            ends = await conn.fetch(
                f"SELECT kind, {agent_binding_sql()} AS bound FROM nodes "
                "WHERE id = ANY($1::uuid[])", [UUID(str(r)) for r in refs])
            # ADR-AZ 06aca125 §5.2 step 3: whoever decides, undoing a merge that
            # touches a skill or an agent binding needs an admin user.
            if (proposal["action_type"] == "merge"
                    and any(is_skill_kind(r["kind"]) or r["bound"] for r in ends)
                    and not await is_admin_user(conn, actor)):
                raise PermissionDenied("reverting a merge that touches a skill "
                                       "or an agent binding requires an admin user")
    if not decider_is_admin and any(is_secret_kind(r["kind"]) for r in ends):
        raise PermissionDenied(
            "reverting a proposal that touches a secret node requires admin")
    # ONE transaction: the event-sourced inverse AND the 'reverted' decision commit
    # together — a half-applied revert (projection rolled back, proposal still
    # 'approved') is the same correctness hole as a half-applied apply.
    async with pool.acquire() as conn, conn.transaction():
        await revert_event(pool, UUID(str(ev)), actor, conn=conn)
        await _p.set_decided(pool, proposal["id"], "reverted", actor, conn=conn)
    return await _p.get_proposal(pool, proposal["id"])


async def _revert_alias(pool: asyncpg.Pool, proposal: dict, actor: str,
                        *, decider_is_admin: bool = False) -> dict:
    """Manual pre-state restore of the canonical_keys redirect (canon is not
    event-sourced). Admin-only (alias confirmation is admin-gated). Fail-safe: if the
    revert pre-state is missing, refuse rather than guess (never blind-DELETE). Latest-
    only guard: refuse if the folded-key mapping changed since apply (analogue of
    revert_event's latest-only check). Restore + mark reverted in ONE txn."""
    if not decider_is_admin:
        raise PermissionDenied("reverting an alias requires admin")
    pl = proposal["payload"]
    scope, sf, canon = pl["scope"], pl["surface_form"], pl["canonical"]
    prev = pl.get("prev_alias")
    if prev is None:
        raise InvalidOperation("alias has no revert pre-state; refusing to guess")
    sf_key = canonical_key(sf)
    async with pool.acquire() as conn:
        async with conn.transaction():
            cur = await conn.fetchval(
                "SELECT canonical FROM canonical_keys WHERE scope=$1 AND key=$2 FOR UPDATE",
                scope, sf_key)
            if cur != canon:
                raise InvalidOperation("alias changed since apply; cannot safely revert")
            if prev.get("ck_existed"):
                await conn.execute(
                    "UPDATE canonical_keys SET canonical=$3 WHERE scope=$1 AND key=$2",
                    scope, sf_key, prev["ck_canonical"])
            else:
                await conn.execute(
                    "DELETE FROM canonical_keys WHERE scope=$1 AND key=$2", scope, sf_key)
            await conn.execute(
                "UPDATE proposals SET status='reverted', decided_at=now(), decided_by=$2 "
                "WHERE id=$1", UUID(str(proposal["id"])), actor)
    return await _p.get_proposal(pool, proposal["id"])


async def _revert_promote(pool: asyncpg.Pool, proposal: dict, actor: str,
                          *, decider_is_admin: bool = False) -> dict:
    """Manual pre-state restore of the registry status flip (schema_registry is not
    event-sourced). Admin-only (promotion confirmation is admin-gated). Fail-safe:
    refuse if the revert pre-state is missing rather than guess. Latest-only guard:
    refuse if the status changed since apply (analogue of revert_event's latest-only
    check). Restore + mark reverted in ONE txn."""
    if not decider_is_admin:
        raise PermissionDenied("reverting a promotion requires admin")
    pl = proposal["payload"]
    scope, name = pl["scope"], pl["name"]
    prev = pl.get("prev_status")
    if prev is None:
        raise InvalidOperation("promotion has no revert pre-state; refusing to guess")
    async with pool.acquire() as conn:
        async with conn.transaction():
            cur = await conn.fetchval(
                "SELECT status FROM schema_registry WHERE scope=$1 AND name=$2 FOR UPDATE",
                scope, name)
            if cur != "established":
                raise InvalidOperation(
                    "registry status changed since apply; cannot safely revert")
            await conn.execute(
                "UPDATE schema_registry SET status=$3 WHERE scope=$1 AND name=$2",
                scope, name, prev)
            await conn.execute(
                "UPDATE proposals SET status='reverted', decided_at=now(), decided_by=$2 "
                "WHERE id=$1", UUID(str(proposal["id"])), actor)
    return await _p.get_proposal(pool, proposal["id"])
