"""Promotion mechanic (S3, registry governance: emerging -> established).

The write path observes every kind/relation into schema_registry but leaves its
status 'emerging' (S1-B: promotion is a curator policy — this is it). This periodic
global scan proposes promoting a value to 'established' once it has been observed
at least `min_count` times. The status is surfaced by the registry tools
(list_kinds/list_relations status filters) and is informational governance, not a
write-path gate — so unlike the LLM/schema-evolution scans (external deps, noisy
candidates) this mechanic is purely mechanical and zero-risk, and ships ON by
default (the deliberate divergence from their opt-in OFF defaults).

Like alias (schema_evolution.py): registry governance is cross-context, so proposals
stage under the '_schema' sentinel context and confirmation is ADMIN-ONLY (apply.py);
schema_registry is NOT event-sourced, so apply stashes the revert pre-state in the
proposal payload in the same txn. Never re-litigated: a (scope, name) with ANY
existing promote proposal is excluded in SQL — pending (create_proposal would dedupe
anyway) or decided (a rejected/reverted promotion is an admin ruling).

Global (not node-scoped): a periodic runner in the worker drives the scan under a
pg advisory lock (one scanner at a time); governance stays conservative (pending).
"""
import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig
from ocellio.curator.schema_evolution import ALIAS_PROPOSAL_CONTEXT
from ocellio.curator.service import submit_proposal

# Registry scopes the write path observes counts under (canon/registry.observe):
# node kinds under 'kind', edge labels under 'relation'. NOT 'context' — the
# token-scoping boundary is not vocabulary to promote.
PROMOTION_SCOPES = ("kind", "relation")

# How often a value must be observed before emerging -> established is proposed.
# Env-tunable (curator_promotion_min_count); a flat count is deliberately simple —
# every proposal is pending/admin-confirmed, so the bar only controls review noise.
PROMOTION_MIN_COUNT = 10

# Same reserved sentinel as alias: registry governance is global (not context-
# scoped), so only a context-unrestricted (admin/global) token sees and confirms.
PROMOTION_PROPOSAL_CONTEXT = ALIAS_PROPOSAL_CONTEXT

# Session advisory-lock key: at most one promotion scan at a time (distinct from
# schema-evolution's 0x05CE11A5 and retrieval-feedback's 0x05CEFEED).
_SCAN_LOCK_KEY = 0x05CE_9106

# Emerging values observed often enough, not yet ruled on. The anti-join (set-keyed
# on target_strings = ['s:'+scope, name] — the 's:' scope tag matches the alias
# scan's convention and keeps the SET key collision-free (a kind named 'relation'
# vs a relation named 'kind' would otherwise share the same set)
# excludes ANY promote proposal for the key: a pending one (create_proposal would
# dedupe anyway — excluding in SQL saves the churn) and a decided one (never
# re-litigate an admin ruling, mirroring retrieval_feedback's policy).
_SCAN_SQL = """
    SELECT sr.scope, sr.name, sr.observed_count
      FROM schema_registry sr
     WHERE sr.scope = ANY($1::text[])
       AND sr.status = 'emerging'
       AND sr.observed_count >= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'promote'
               AND p.target_strings @> ARRAY['s:' || sr.scope, sr.name]
               AND p.target_strings <@ ARRAY['s:' || sr.scope, sr.name])
     ORDER BY sr.observed_count DESC, sr.scope, sr.name
     LIMIT $3
"""


async def scan_promotion_candidates(
    pool: asyncpg.Pool, *, min_count: int = PROMOTION_MIN_COUNT, limit: int = 100,
) -> list[dict]:
    """Emerging schema_registry rows (kind/relation) observed >= min_count,
    most-observed first. Names that canonicalise to 'secret' are excluded
    (fail-closed: registry governance never surfaces secret vocabulary), and
    keys already ruled on (any promote proposal) are excluded in SQL."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(_SCAN_SQL, list(PROMOTION_SCOPES), min_count, limit)
    return [{"scope": r["scope"], "name": r["name"],
             "observed_count": int(r["observed_count"])}
            for r in rows if not is_secret_kind(r["name"])]


async def run_promotion_once(
    pool: asyncpg.Pool, *, min_count: int = PROMOTION_MIN_COUNT,
    config: GovernanceConfig = DEFAULT_GOVERNANCE,
) -> list[dict]:
    """Submit a promote proposal per well-observed emerging kind/relation. Runs
    under a pg advisory lock so only one scanner proceeds (e.g. across a rolling
    deploy that briefly overlaps two curator-worker containers); pending/admin."""
    out: list[dict] = []
    async with pool.acquire() as lock_conn:
        got = await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", _SCAN_LOCK_KEY)
        if not got:
            return out  # another scanner holds the lock; skip this pass
        try:
            for c in await scan_promotion_candidates(pool, min_count=min_count):
                # Simple, documented signal: 0.5 at the min_count bar, 1.0 once a
                # value is observed twice the bar — purely for reviewer ordering
                # (governance default stays pending; nothing auto-applies).
                confidence = min(1.0, c["observed_count"] / (2 * min_count))
                rationale = (
                    f"'{c['name']}' ({c['scope']}) observed {c['observed_count']}× — "
                    f"promote emerging → established. Registry status only (no node "
                    f"or edge is touched); admin-only.")
                prop = await submit_proposal(
                    pool, action_type="promote",
                    payload={"scope": c["scope"], "name": c["name"],
                             "from_status": "emerging", "to_status": "established",
                             "observed_count": c["observed_count"]},
                    confidence=confidence, proposed_by="promotion",
                    target_refs=[], target_strings=[f"s:{c['scope']}", c["name"]],
                    context=PROMOTION_PROPOSAL_CONTEXT, rationale=rationale,
                    config=config)
                if prop is not None:  # defensive: promote is not a pair action
                    out.append(prop)
        finally:
            await lock_conn.execute("SELECT pg_advisory_unlock($1)", _SCAN_LOCK_KEY)
    return out
