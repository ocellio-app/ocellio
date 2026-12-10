"""Curator proposal lifecycle over the staging table `proposals`.

Pure persistence: create (with dedupe), list/count, get, and set_decided.
Applying a proposal lives in apply.py; routing pending-vs-auto in governance.py.
"""
import json
import logging
from collections.abc import Collection
from uuid import UUID

import asyncpg

from ocellio.core.rows import as_dict
from ocellio.domain.errors import DomainError
from ocellio.domain.ids import new_id

_log = logging.getLogger("ocellio.curator.proposals")

_COLS = ("id, action_type, payload, confidence, rationale, status, proposed_by, "
         "target_refs, context, created_at, decided_at, decided_by, target_strings")

# merge (S3-A) and link (S3-B/S3-D) compete for the same node PAIRS; the curator
# disjointness invariant says a pair must never hold BOTH pending. The scan-side
# guards (consolidation/linking/retrieval_feedback) filter candidates; this map
# drives the insert-time enforcement in create_proposal (the race-proof backstop).
_OPPOSITE_PAIR_ACTION = {"merge": "link", "link": "merge"}

# Same set-keyed predicate create_proposal dedupes on and find_pending matches.
_PENDING_MATCH_SQL = (
    f"SELECT {_COLS} FROM proposals "
    "WHERE status = 'pending' AND action_type = $1 AND context = $2 "
    "AND target_refs @> $3 AND target_refs <@ $3 "
    "AND target_strings @> $4 AND target_strings <@ $4 LIMIT 1")


def _row(r: asyncpg.Record | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["payload"] = as_dict(d["payload"])
    d["target_refs"] = [str(x) for x in d["target_refs"]]
    d["target_strings"] = list(d.get("target_strings") or [])
    return d


async def create_proposal(
    pool: asyncpg.Pool,
    *,
    action_type: str,
    payload: dict,
    confidence: float,
    proposed_by: str,
    target_refs: list,
    context: str,
    rationale: str | None = None,
    status: str = "pending",
    target_strings: list | None = None,
) -> dict | None:
    """Insert a proposal. Dedupe: if an identical PENDING proposal already exists
    (same action_type + same target_refs *set* + same target_strings *set* + same
    context), return it instead of inserting a duplicate (curator scans are idempotent
    / retried). Node mechanics key on target_refs (uuids); schema mechanics key on
    target_strings (e.g. an alias's [scope, surface_form, canonical]) with empty refs.

    DISJOINTNESS (insert-time backstop for the scan-side guards): a PAIR proposal
    (merge/link, exactly 2 refs) is refused — returns None, nothing inserted — when
    the OPPOSITE action type already has a pending proposal for the same pair+context
    (matching the conservative semantics both scan sides implement). Pair creators
    serialize on a pair-keyed advisory xact lock so two opposite-type inserts can
    never slip past each other's check; the INSERT itself is race-proof via
    ON CONFLICT on the partial unique index proposals_pending_uniq (0016).

    target_refs are normalized ASCENDING before insert (set semantics; the dedupe
    predicate is order-insensitive anyway) so exact-array uniqueness == set
    uniqueness. target_strings are NOT sorted — their order is semantic."""
    refs = sorted(UUID(str(r)) for r in target_refs)
    strs = list(target_strings or [])
    is_pair = action_type in _OPPOSITE_PAIR_ACTION and len(refs) == 2
    async with pool.acquire() as conn, conn.transaction():
        if is_pair:
            # Pair-keyed lock (held to commit): serializes ALL create_proposal calls
            # for this pair+context across action types, closing the check/insert race.
            key = f"{context}|{refs[0]}|{refs[1]}"
            await conn.fetchval(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)
            blocked = await conn.fetchval(
                "SELECT 1 FROM proposals WHERE status = 'pending' AND action_type = $1 "
                "AND context = $2 AND target_refs @> $3 AND target_refs <@ $3 LIMIT 1",
                _OPPOSITE_PAIR_ACTION[action_type], context, refs)
            if blocked:
                _log.debug("disjointness: pending %s blocks new %s for pair %s (%s)",
                           _OPPOSITE_PAIR_ACTION[action_type], action_type, refs, context)
                return None
        dup = await conn.fetchrow(_PENDING_MATCH_SQL, action_type, context, refs, strs)
        if dup is not None:
            return _row(dup)
        row = await conn.fetchrow(
            f"""INSERT INTO proposals
                  (id, action_type, payload, confidence, rationale, status,
                   proposed_by, target_refs, context, target_strings)
                VALUES ($1,$2,$3::jsonb,$4,$5,$6,$7,$8,$9,$10)
                ON CONFLICT (action_type, context, target_refs, target_strings)
                WHERE status = 'pending' DO NOTHING
                RETURNING {_COLS}""",
            new_id(), action_type, json.dumps(payload, default=str), confidence,
            rationale, status, proposed_by, refs, context, strs)
        if row is None:  # lost an insert race (non-pair path) — return the winner
            row = await conn.fetchrow(_PENDING_MATCH_SQL, action_type, context, refs, strs)
    return _row(row)


async def find_pending(pool: asyncpg.Pool, *, action_type: str, target_refs: list,
                       context: str, target_strings: list | None = None) -> dict | None:
    """The pending proposal for this (action_type, target_refs *set*, target_strings
    *set*, context), if any — same predicate create_proposal dedupes on. Lets a
    mechanic upgrade or retract an already-staged proposal instead of duplicating."""
    refs = [UUID(str(r)) for r in target_refs]
    strs = list(target_strings or [])
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_PENDING_MATCH_SQL, action_type, context, refs, strs)
    return _row(row)


async def relabel_pending(pool: asyncpg.Pool, proposal_id, *, payload: dict,
                          proposed_by: str, rationale: str | None) -> dict | None:
    """Update a STILL-PENDING proposal's payload/proposed_by/rationale in place (e.g.
    upgrade a mechanical 'mentions' link to an LLM-named relation). Guarded on
    status='pending' so a concurrently-decided proposal is never mutated."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE proposals SET payload = $2::jsonb, proposed_by = $3, rationale = $4 "
            "WHERE id = $1 AND status = 'pending'",
            proposal_id, json.dumps(payload, default=str), proposed_by, rationale)
    return await get_proposal(pool, proposal_id)


def _filter(status: str | None, context: str | None,
            target_any: Collection[str] | None = None) -> tuple[str, list]:
    """Build a WHERE clause + positional params for the optional filters.
    ``target_any``: only proposals with at least one target in this set — the
    project filter of the triage, in SQL so it applies before LIMIT (Review
    a43: filtered after the cap, older proposals of a project fell out)."""
    clauses: list[str] = []
    params: list = []
    if status is not None:
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    if context is not None:
        params.append(context)
        clauses.append(f"context = ${len(params)}")
    if target_any is not None:
        params.append([UUID(str(t)) for t in target_any])
        clauses.append(f"target_refs && ${len(params)}::uuid[]")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


async def list_proposals(
    pool: asyncpg.Pool, *, status: str | None = None, context: str | None = None,
    limit: int = 100, offset: int = 0, target_any: Collection[str] | None = None,
) -> list[dict]:
    where, params = _filter(status, context, target_any)
    n = len(params)
    params += [limit, offset]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_COLS} FROM proposals {where} "
            f"ORDER BY created_at DESC LIMIT ${n+1} OFFSET ${n+2}", *params)
    return [_row(r) for r in rows]


async def count_proposals(pool: asyncpg.Pool, *, status: str | None = None,
                          context: str | None = None,
                          target_any: Collection[str] | None = None) -> int:
    where, params = _filter(status, context, target_any)
    async with pool.acquire() as conn:
        return await conn.fetchval(f"SELECT count(*) FROM proposals {where}", *params)


async def get_proposal(pool: asyncpg.Pool, proposal_id) -> dict | None:
    async with pool.acquire() as conn:
        r = await conn.fetchrow(f"SELECT {_COLS} FROM proposals WHERE id = $1",
                                UUID(str(proposal_id)))
    return _row(r)


async def reject_pending_for_pair(pool: asyncpg.Pool, *, action_type: str,
                                  target_refs: list, context: str,
                                  decided_by: str,
                                  conn: asyncpg.Connection | None = None) -> int:
    """Auto-reject every PENDING `action_type` proposal for this pair+context
    (set-keyed on target_refs). Apply-time disjointness retract: once a merge
    applies, a stale pending link for the pair is moot (and vice versa) — legacy
    contradictory rows must not linger for review. Returns how many were rejected.

    If `conn` is given, run inside the caller's transaction (atomic with the apply)."""
    refs = [UUID(str(r)) for r in target_refs]
    sql = ("UPDATE proposals SET status = 'rejected', decided_at = now(), "
           "decided_by = $1 "
           "WHERE status = 'pending' AND action_type = $2 AND context = $3 "
           "AND target_refs @> $4 AND target_refs <@ $4")
    if conn is not None:
        res = await conn.execute(sql, decided_by, action_type, context, refs)
    else:
        async with pool.acquire() as c:
            res = await c.execute(sql, decided_by, action_type, context, refs)
    return int(res.rsplit(" ", 1)[-1])


async def expire_stale(pool: asyncpg.Pool, *, ttl_days: int) -> int:
    """Expire PENDING proposals older than `ttl_days` (S5-P2 ADR 2026-08-01,
    decision 3: "An inbox that only grows is not an inbox"). Only status='pending'
    rows age out — decided proposals (approved/rejected/auto_applied/expired/...) are
    left untouched. Returns how many rows were expired."""
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE proposals SET status='expired', decided_at=now(), "
            "decided_by='curator:expiry' "
            "WHERE status='pending' AND created_at < now() - make_interval(days => $1)",
            ttl_days)
    return int(res.rsplit(" ", 1)[-1])


async def set_decided(pool: asyncpg.Pool, proposal_id, status: str, decided_by: str,
                      *, applied_event_id=None, require_pending: bool = False,
                      conn: asyncpg.Connection | None = None) -> None:
    """Record the terminal decision; optionally stamp applied_event_id into the
    payload so revert_proposal can find the event to invert.

    `require_pending` (used by the plain-reject path): guard the UPDATE on
    status='pending' and raise DomainError if it matched nothing — a proposal that
    was concurrently auto-applied/approved must NOT be overwritten to 'rejected'
    (that would strand a live edge/merge, make revert refuse, and lie in the audit).
    The applied_event_id (apply) path is already serialized upstream by _claim_pending
    and the revert path deliberately transitions a non-pending row, so neither sets it.

    If `conn` is given, run on it (inside the caller's transaction) so the decision
    commits ATOMICALLY with the projection mutation it accompanies — a crash between
    them must not leave a merge/link/revert half-applied with the proposal still
    pending/approved. Otherwise acquire a connection."""
    if conn is not None:
        await _set_decided(conn, proposal_id, status, decided_by, applied_event_id,
                           require_pending)
        return
    async with pool.acquire() as c:
        await _set_decided(c, proposal_id, status, decided_by, applied_event_id,
                           require_pending)


async def _set_decided(conn: asyncpg.Connection, proposal_id, status: str,
                       decided_by: str, applied_event_id,
                       require_pending: bool = False) -> None:
    if applied_event_id is not None:
        await conn.execute(
            "UPDATE proposals SET status = $1, decided_at = now(), decided_by = $2, "
            "payload = payload || jsonb_build_object('applied_event_id', $3::text) "
            "WHERE id = $4",
            status, decided_by, str(applied_event_id), UUID(str(proposal_id)))
    else:
        guard = " AND status = 'pending'" if require_pending else ""
        res = await conn.execute(
            "UPDATE proposals SET status = $1, decided_at = now(), decided_by = $2 "
            f"WHERE id = $3{guard}", status, decided_by, UUID(str(proposal_id)))
        if require_pending and int(res.rsplit(" ", 1)[-1]) == 0:
            raise DomainError("cannot reject a non-pending proposal")
