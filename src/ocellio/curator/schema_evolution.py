"""Schema-Evolution mechanic (S3-C, v1 = alias clustering for SOFT scopes).

The write-path canonicalization (canon/resolve.py Layers 1-3) folds case/separator/
accent variants ('ACME Labs' == 'acme-labs') but leaves semantic spelling variants
('privat'/'private') as SEPARATE canonical values — they silently fragment the graph.
This mechanic periodically clusters the known canonical values per soft scope by
pg_trgm similarity and PROPOSES redirecting the less-used spelling's folded key onto
the more-used canonical (a canonical_keys redirect). Once an admin approves, every
FUTURE write of the variant (and its case/separator forms) auto-maps via resolve_label
Layer-1, and usage re-consolidates onto one canonical.

FORWARD-ONLY: approving an alias only affects FUTURE writes. Existing nodes/edges keep
their stored kind/label, and their schema_registry counts are NOT folded — migrating
historical rows is the separate (LLM-prompt) data-migration workstream, not this scan.

Scope: kind + label only. `context` is the token-scoping boundary — aliasing it would
reroute future writes across scopes (data bleed) and is unrecoverable, so it is NEVER a
candidate here (defence-in-depth: apply also rejects scope='context'). Alias apply/revert
is admin-only. Promotion (emerging->established) is the sibling mechanic in promotion.py.

Global (not node-scoped): a separate periodic runner in the worker drives the scan under
a pg advisory lock (one scanner at a time); governance stays conservative (pending).
"""
from dataclasses import dataclass

import asyncpg

from ocellio.auth.scope import is_secret_kind, is_skill_kind
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig
from ocellio.curator.service import submit_proposal

# Soft scopes whose values resolve_label/canonical_keys actually canonicalise. NOT
# 'context' (security boundary) and NOT 'relation' (edge labels resolve under 'label').
ALIAS_SCOPES = ("kind", "label")

# schema_registry counts live under a different scope than canonical_keys for labels:
# kinds are observed under 'kind', but edge labels are observed under 'relation'.
_COUNT_SCOPE = {"kind": "kind", "label": "relation"}

# Default trgm bar. CAUTION: pg_trgm is a COARSE signal here — measured real variants
# sit ~0.58-0.67 (privat/private 0.67, organisation/organization 0.63) while intentional
# English plurals (note/notes, task/tasks) sit ~0.57, right at the edge. 0.58 catches the
# clear variants and just excludes those plurals, but the bands overlap, so false friends
# WILL surface — which is why every proposal is PENDING/admin-confirmed (human is the
# backstop) and the threshold is env-tunable (curator_alias_sim_threshold). Embedding-based
# clustering (true synonyms, no plural false-friends) is the quality follow-up.
ALIAS_SIM_THRESHOLD = 0.58

# Schema aliases are global (not context-scoped); stage them under a sentinel context so
# only a context-unrestricted (admin/global) token sees and confirms them. RESERVED
# operational namespace — do not create user nodes in a '_schema' context.
ALIAS_PROPOSAL_CONTEXT = "_schema"

# Session advisory-lock key so at most one schema scan runs at a time (e.g. across a
# rolling deploy that briefly overlaps two curator-worker containers).
_SCAN_LOCK_KEY = 0x05CE_11A5


@dataclass(frozen=True)
class AliasCandidate:
    scope: str
    surface_form: str   # the less-used spelling that will auto-map away
    canonical: str      # the more-used spelling kept as the target
    confidence: float   # trgm similarity


def _target_strings(scope: str, surface_form: str, canonical: str) -> list[str]:
    # Direction-independent (sorted surface/canonical so re-scans dedup regardless of
    # which way 'more-observed' tips) but scope-tagged so cross-scope pairs can't collide.
    return sorted([f"s:{scope}", surface_form, canonical])


# Cluster the DISTINCT canonical values of one scope (each unordered pair once via
# a.canonical < b.canonical). Skip a pair already decided (rejected/reverted) so the
# hourly scan does not re-surface a pair an admin already ruled on. observed_count
# (scope-qualified to the count scope) decides direction.
_SCAN_SQL = """
    WITH vals AS (SELECT DISTINCT canonical FROM canonical_keys WHERE scope = $1)
    SELECT a.canonical AS x, b.canonical AS y,
           similarity(a.canonical, b.canonical) AS sim,
           coalesce((SELECT observed_count FROM schema_registry
                      WHERE scope = $4 AND name = a.canonical), 0) AS xc,
           coalesce((SELECT observed_count FROM schema_registry
                      WHERE scope = $4 AND name = b.canonical), 0) AS yc
      FROM vals a JOIN vals b ON a.canonical < b.canonical
     WHERE similarity(a.canonical, b.canonical) >= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'alias' AND p.status <> 'pending'
               AND p.target_strings @> ARRAY['s:' || $1, a.canonical, b.canonical]
               AND p.target_strings <@ ARRAY['s:' || $1, a.canonical, b.canonical])
     ORDER BY sim DESC LIMIT $3
"""


async def scan_alias_candidates(
    pool: asyncpg.Pool, *, scope: str, sim_threshold: float = ALIAS_SIM_THRESHOLD,
    limit: int = 100,
) -> list[AliasCandidate]:
    """Spelling-variant pairs in one soft scope, best-first. The more-observed spelling
    is kept as canonical (tie -> the lexicographically smaller, deterministic)."""
    if scope == "context":
        return []  # never alias the scoping boundary
    count_scope = _COUNT_SCOPE.get(scope, scope)
    async with pool.acquire() as conn:
        rows = await conn.fetch(_SCAN_SQL, scope, sim_threshold, limit, count_scope)
    out: list[AliasCandidate] = []
    for r in rows:
        x, y = r["x"], r["y"]
        if scope == "kind" and (is_secret_kind(x) or is_secret_kind(y)):
            continue  # never touch the secret kind
        if scope == "kind" and (is_skill_kind(x) or is_skill_kind(y)):
            continue  # nor the skill kind (ADR-AZ 06aca125: not aliasable)
        if r["xc"] >= r["yc"]:
            canonical, surface = x, y      # x is the smaller, so ties keep x
        else:
            canonical, surface = y, x
        out.append(AliasCandidate(scope=scope, surface_form=surface, canonical=canonical,
                                  confidence=max(0.0, min(1.0, float(r["sim"])))))
    return out


async def run_schema_evolution_scan(
    pool: asyncpg.Pool, *, sim_threshold: float = ALIAS_SIM_THRESHOLD,
    config: GovernanceConfig = DEFAULT_GOVERNANCE,
) -> list[dict]:
    """Scan every soft scope and submit an alias proposal per spelling-variant pair
    (deduped on the scope-tagged [s:scope, surface, canonical] string set). Runs under a
    pg advisory lock so only one scanner proceeds; pending/admin-confirmed."""
    out: list[dict] = []
    async with pool.acquire() as lock_conn:
        got = await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", _SCAN_LOCK_KEY)
        if not got:
            return out  # another scanner holds the lock; skip this pass
        try:
            for scope in ALIAS_SCOPES:
                for c in await scan_alias_candidates(pool, scope=scope, sim_threshold=sim_threshold):
                    rationale = (
                        f"spelling variant (trgm={c.confidence:.3f}, scope={c.scope}): "
                        f"'{c.surface_form}' → '{c.canonical}'. Approving auto-maps FUTURE "
                        f"writes of '{c.surface_form}' to '{c.canonical}' (existing rows are "
                        f"not migrated). Admin-only.")
                    prop = await submit_proposal(
                        pool, action_type="alias",
                        payload={"scope": c.scope, "surface_form": c.surface_form,
                                 "canonical": c.canonical},
                        confidence=c.confidence, proposed_by="schema-evolution",
                        target_refs=[],
                        target_strings=_target_strings(c.scope, c.surface_form, c.canonical),
                        context=ALIAS_PROPOSAL_CONTEXT, rationale=rationale, config=config)
                    if prop is not None:  # defensive: alias is not a pair action today
                        out.append(prop)
        finally:
            await lock_conn.execute("SELECT pg_advisory_unlock($1)", _SCAN_LOCK_KEY)
    return out
