"""Retrieval-Feedback mechanic (S3-D).

Embeddings/titles cluster nodes by *textual* similarity; this mechanic adds a
*usage* signal. The retrieval write-side (`retrieval.feedback.record_co_retrieval`)
logs which active nodes search returns together, per context, into `co_retrieval`.
This periodic scan proposes a weak `mentions` link for pairs that are frequently
co-retrieved BUT not yet linked by an active edge — relatedness that surfaces from
how people actually query, which the embedding band (S3-B) misses.

Disjointness with S3-B/S3-A: this proposes the SAME action_type='link' with the SAME
weak 'mentions' label and SAME target_refs set, so create_proposal dedups against an
existing pending auto-link for the pair (no duplicate), and the edge anti-join means an
already-linked pair never resurfaces. An admin-decided (rejected/reverted) link for the
pair is also excluded so the scan never re-litigates a human decision.

Conservative governance (pending). Global, lock-guarded like schema-evolution. INERT
until real retrieval traffic populates `co_retrieval` (i.e. post-migration), which is
why the recorder + this scan ship OFF by default.
"""
import logging

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig
from ocellio.curator.linking import DEFAULT_LINK_LABEL
from ocellio.curator.service import submit_proposal
from ocellio.curator.thresholds import MERGE_SIM_THRESHOLD, TITLE_MERGE_THRESHOLD

_log = logging.getLogger("ocellio.curator.retrieval_feedback")

# Minimum times a pair must be co-retrieved before it is worth proposing a link.
# Env-tunable (curator_retrieval_min_count); a low bar is fine because every proposal
# is pending/admin-confirmed and the edge/decision anti-joins prevent re-surfacing.
RETRIEVAL_MIN_COUNT = 3

# Session advisory-lock key: at most one retrieval-feedback scan at a time (distinct
# from schema-evolution's 0x05CE11A5 so the two global scanners never block each other).
_SCAN_LOCK_KEY = 0x05CE_FEED

# Frequently co-retrieved, both active, not already edge-linked (either direction), and
# no admin-decided link proposal for the same pair. a_id < b_id is the table invariant,
# so a_id is the deterministic src (matches linking.py's smaller-uuid-is-src rule).
#
# DISJOINTNESS (honours the linking.py _BAND_SQL invariant): a pair must never get both a
# MERGE (S3-A) and a LINK proposal. Two guards:
#  (a) Merge BAND — a co-retrieved pair is often also a near-duplicate, so exclude the
#      consolidation merge band by title trgm (>= merge_title_thresh) and, when BOTH
#      embeddings exist, by embedding cosine (>= merge_thresh, i.e. distance <= 1-merge_thresh).
#      LEFT JOIN so a pair missing an embedding is still eligible (title gate alone).
#  (b) Pending MERGE — a pair can MOVE into the merge band after a link was eligible (an edit
#      re-embeds it), so also exclude any pair that already has a PENDING merge proposal. The
#      symmetric guard (consolidation skipping pairs with a pending link) lives in
#      consolidation.py; together they keep merge/link proposals mutually exclusive.
# Overlap with S3-B's LINK band needs no gate: that mechanic proposes the SAME
# action_type='link' + target_refs, so create_proposal dedups it.
#
# Every cross-table check is scoped to cr.context — context is the token-scoping boundary,
# and edges/proposals are context-scoped, so a relation in a DIFFERENT context must never
# suppress (or be confused with) one in this context.
_SCAN_SQL = """
    SELECT cr.a_id, cr.b_id, cr.context, cr.count,
           na.kind AS a_kind, nb.kind AS b_kind
      FROM co_retrieval cr
      JOIN nodes na ON na.id = cr.a_id AND na.status = 'active'
      JOIN nodes nb ON nb.id = cr.b_id AND nb.status = 'active'
      LEFT JOIN embeddings ea ON ea.node_id = cr.a_id
      LEFT JOIN embeddings eb ON eb.node_id = cr.b_id
     WHERE cr.count >= $1
       AND similarity(na.title, nb.title) < $2
       AND (ea.vector IS NULL OR eb.vector IS NULL
            OR (ea.vector <=> eb.vector) > $3)
       AND NOT EXISTS (
            SELECT 1 FROM edges e
             WHERE e.valid_to IS NULL AND e.context = cr.context
               AND ((e.src_id = cr.a_id AND e.dst_id = cr.b_id)
                 OR (e.src_id = cr.b_id AND e.dst_id = cr.a_id)))
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'link' AND p.status <> 'pending'
               AND p.context = cr.context
               AND p.target_refs @> ARRAY[cr.a_id, cr.b_id]
               AND p.target_refs <@ ARRAY[cr.a_id, cr.b_id])
       AND NOT EXISTS (
            SELECT 1 FROM proposals pm
             WHERE pm.action_type = 'merge' AND pm.status = 'pending'
               AND pm.context = cr.context
               AND pm.target_refs @> ARRAY[cr.a_id, cr.b_id]
               AND pm.target_refs <@ ARRAY[cr.a_id, cr.b_id])
     ORDER BY cr.count DESC, cr.last_seen DESC
     LIMIT $4
"""


async def scan_retrieval_candidates(
    pool: asyncpg.Pool, *, min_count: int = RETRIEVAL_MIN_COUNT,
    merge_thresh: float = MERGE_SIM_THRESHOLD,
    merge_title_threshold: float = TITLE_MERGE_THRESHOLD, limit: int = 100,
) -> list[dict]:
    """Co-retrieved-but-unlinked pairs, most-co-retrieved first. Secret nodes excluded
    (never link a secret via an automated usage signal); consolidation merge-band pairs
    excluded so a pair is never both merged and linked (see _SCAN_SQL)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(_SCAN_SQL, min_count, merge_title_threshold,
                                1.0 - merge_thresh, limit)
    out: list[dict] = []
    for r in rows:
        if is_secret_kind(r["a_kind"]) or is_secret_kind(r["b_kind"]):
            continue
        out.append({"src_id": str(r["a_id"]), "dst_id": str(r["b_id"]),
                    "context": r["context"], "count": int(r["count"])})
    return out


async def run_retrieval_feedback_scan(
    pool: asyncpg.Pool, *, min_count: int = RETRIEVAL_MIN_COUNT,
    config: GovernanceConfig = DEFAULT_GOVERNANCE,
) -> list[dict]:
    """Propose a weak 'mentions' link per frequently co-retrieved unlinked pair.
    Lock-guarded (one scanner at a time); pending/admin-confirmed."""
    out: list[dict] = []
    async with pool.acquire() as lock_conn:
        got = await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", _SCAN_LOCK_KEY)
        if not got:
            return out  # another scanner holds the lock; skip this pass
        try:
            for c in await scan_retrieval_candidates(pool, min_count=min_count):
                rationale = (
                    f"co-retrieved together {c['count']}× by search but not linked — "
                    f"usage-relatedness the embedding band misses. Proposing a weak "
                    f"'{DEFAULT_LINK_LABEL}' link; refine the relation on approval.")
                # confidence=0.0 is a HARD placeholder: there is no confidence model
                # for the usage signal yet. Under the ADR 2026-08-01 link-auto-apply
                # governance (Entscheidung 1) these therefore ALWAYS stage as pending
                # (0.0 < curator_link_auto_threshold) and fill the human inbox — a
                # DELIBERATE exception documented as Entscheidung 1a (this feature is
                # default-off; revisit — fit a confidence model — when it is enabled).
                prop = await submit_proposal(
                    pool, action_type="link",
                    payload={"src_id": c["src_id"], "dst_id": c["dst_id"],
                             "label": DEFAULT_LINK_LABEL},
                    confidence=0.0, proposed_by="retrieval-feedback",
                    target_refs=[c["src_id"], c["dst_id"]], context=c["context"],
                    rationale=rationale, config=config)
                if prop is not None:  # None: a pending merge won the pair (disjointness)
                    out.append(prop)
        finally:
            await lock_conn.execute("SELECT pg_advisory_unlock($1)", _SCAN_LOCK_KEY)
    return out
