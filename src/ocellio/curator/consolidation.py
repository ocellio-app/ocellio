"""Consolidation / Distillation mechanic (S3-A).

Finds near-duplicate active nodes and proposes merging them. Similarity is the
embedding cosine (primary, over the HNSW index) with a `pg_trgm` title-similarity
fallback that also catches nodes lacking an embedding. The older node wins the
merge target (ids are uuid7 → time-sortable, so the smaller id is older); the
confidence is the similarity score. Idempotent: `submit_proposal` dedupes a pair
that already has a pending merge proposal.

S3-A scans the whole context with a self-join (O(n²)); a per-node KNN scan is a
later optimisation when graphs grow. Governance default stages every proposal.
"""
import logging
import re
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from ocellio.auth.scope import agent_binding_sql, is_secret_kind, is_skill_kind
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig
from ocellio.curator.service import submit_proposal
from ocellio.curator.thresholds import MERGE_SIM_THRESHOLD, TITLE_MERGE_THRESHOLD

_log = logging.getLogger("ocellio.curator.consolidation")

_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})\b")
_VERSION_RE = re.compile(r"\bv\d+(?:\.\d+)*\b", re.IGNORECASE)


def is_series_pair(title_a: str, title_b: str) -> bool:
    """True, wenn beide Titel Serien-Tokens derselben Kategorie tragen und sich
    diese unterscheiden — datierte Reports, Versions-Ketten (ADR 2026-08-01,
    Entscheidung 2). Solche Paare sind Serien-Nachbarn, keine Duplikate."""
    for rx in (_DATE_RE, _VERSION_RE):
        a, b = set(rx.findall(title_a)), set(rx.findall(title_b))
        if a and b and a != b:
            return True
    return False


@dataclass(frozen=True)
class Candidate:
    into_id: UUID    # older node — kept as the merge target
    from_id: UUID    # newer node — merged away
    into_title: str
    from_title: str
    confidence: float
    via: str         # "embedding" | "title"


# a.id < b.id (uuid7) → a is older → a is the merge target. Each unordered pair once.
# We SELECT the kinds so the Python pass can drop any secret-kind node — secret
# titles must never reach a proposal's rationale / the review surfaces (is_secret_kind
# is canonical-aware, so 'SECRET'/'se-cret' variants are caught too). The bound
# flags let it drop the pairs the merge structure lock refuses (ADR-AZ 06aca125).
_EMBED_SQL = """
    SELECT a.id AS into_id, b.id AS from_id, a.title AS into_title,
           b.title AS from_title, a.kind AS into_kind, b.kind AS from_kind,
           {bound_a} AS into_bound, {bound_b} AS from_bound,
           1.0 - (ea.vector <=> eb.vector) AS sim
      FROM nodes a
      JOIN embeddings ea ON ea.node_id = a.id
      JOIN nodes b ON b.context = a.context AND b.status = 'active' AND a.id < b.id
      JOIN embeddings eb ON eb.node_id = b.id
     WHERE a.status = 'active' AND a.context = $1
       AND (ea.vector <=> eb.vector) <= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'link' AND p.status = 'pending' AND p.context = a.context
               AND p.target_refs @> ARRAY[a.id, b.id]
               AND p.target_refs <@ ARRAY[a.id, b.id])
     ORDER BY sim DESC
     LIMIT $3
""".format(bound_a=agent_binding_sql("a"), bound_b=agent_binding_sql("b"))

_TRGM_SQL = """
    SELECT a.id AS into_id, b.id AS from_id, a.title AS into_title,
           b.title AS from_title, a.kind AS into_kind, b.kind AS from_kind,
           {bound_a} AS into_bound, {bound_b} AS from_bound,
           similarity(a.title, b.title) AS sim
      FROM nodes a
      JOIN nodes b ON b.context = a.context AND b.status = 'active' AND a.id < b.id
     WHERE a.status = 'active' AND a.context = $1
       AND similarity(a.title, b.title) >= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'link' AND p.status = 'pending' AND p.context = a.context
               AND p.target_refs @> ARRAY[a.id, b.id]
               AND p.target_refs <@ ARRAY[a.id, b.id])
     ORDER BY sim DESC
     LIMIT $3
""".format(bound_a=agent_binding_sql("a"), bound_b=agent_binding_sql("b"))


async def scan_consolidation_candidates(
    pool: asyncpg.Pool, *, context: str, sim_threshold: float = MERGE_SIM_THRESHOLD,
    title_threshold: float = TITLE_MERGE_THRESHOLD, limit: int = 200,
) -> list[Candidate]:
    """Return near-duplicate pairs in `context`, best-first, deduped across the
    embedding and title passes (embedding score wins when a pair appears in both)."""
    seen: dict[tuple, Candidate] = {}

    def _add(r, via: str) -> None:
        # Never propose touching a secret node — its title would leak into the
        # proposal rationale and the review surfaces (web /proposals + MCP).
        if is_secret_kind(r["into_kind"]) or is_secret_kind(r["from_kind"]):
            return
        # ADR-AZ 06aca125 §5.2: never propose a merge the structure lock would
        # refuse — a bound endpoint, or a skill paired with a non-skill node.
        if r["into_bound"] or r["from_bound"] or (
                is_skill_kind(r["into_kind"]) != is_skill_kind(r["from_kind"])):
            return
        # Series-neighbours (dated reports, version chains) are not duplicates —
        # skip regardless of similarity signal (ADR 2026-08-01, Entscheidung 2).
        if is_series_pair(r["into_title"], r["from_title"]):
            _log.debug("consolidation: skipping series pair %r / %r",
                       r["into_title"], r["from_title"])
            return
        key = (r["into_id"], r["from_id"])
        sim = max(0.0, min(1.0, float(r["sim"])))
        cur = seen.get(key)
        if cur is None or sim > cur.confidence:
            seen[key] = Candidate(
                into_id=r["into_id"], from_id=r["from_id"],
                into_title=r["into_title"], from_title=r["from_title"],
                confidence=sim, via=via)

    async with pool.acquire() as conn:
        emb_rows = await conn.fetch(_EMBED_SQL, context, 1.0 - sim_threshold, limit)
        trg_rows = await conn.fetch(_TRGM_SQL, context, title_threshold, limit)
    for r in emb_rows:
        _add(r, "embedding")
    for r in trg_rows:
        _add(r, "title")

    return sorted(seen.values(), key=lambda c: c.confidence, reverse=True)[:limit]


async def run_consolidation(
    pool: asyncpg.Pool, *, context: str, sim_threshold: float = MERGE_SIM_THRESHOLD,
    title_threshold: float = TITLE_MERGE_THRESHOLD, limit: int = 200,
    config: GovernanceConfig = DEFAULT_GOVERNANCE,
) -> list[dict]:
    """Scan `context` and submit a merge proposal per candidate pair (deduped)."""
    candidates = await scan_consolidation_candidates(
        pool, context=context, sim_threshold=sim_threshold,
        title_threshold=title_threshold, limit=limit)
    out: list[dict] = []
    for c in candidates:
        rationale = (f"near-duplicate via {c.via} (sim={c.confidence:.3f}): "
                     f"'{c.from_title}' → '{c.into_title}'")
        prop = await submit_proposal(
            pool, action_type="merge",
            payload={"into_id": c.into_id, "from_id": c.from_id},
            confidence=c.confidence, proposed_by="consolidation",
            target_refs=[c.into_id, c.from_id], context=context,
            rationale=rationale, config=config)
        if prop is not None:  # None: a pending link won the pair (disjointness)
            out.append(prop)
    return out


# --- node-scoped (event-trigger path) --------------------------------------
# Find near-dups of ONE node (the just-written node from the outbox trigger),
# not the whole context. Older node (uuid7 = time-sortable) is the merge target.
# DISJOINTNESS (symmetric to linking.py _BAND_SQL): skip a pair that already has a PENDING
# link proposal — a pair can move into the merge band after a link became eligible (this
# node was just re-embedded). Together with the link mechanics' merge-band exclusion this
# keeps merge/link proposals mutually exclusive. Context-scoped (s.context).
_EMBED_NODE_SQL = """
    SELECT o.id AS other_id, o.title AS other_title, o.kind AS other_kind,
           {bound_o} AS other_bound,
           1.0 - (es.vector <=> eo.vector) AS sim
      FROM nodes s
      JOIN embeddings es ON es.node_id = s.id
      JOIN nodes o ON o.context = s.context AND o.status = 'active' AND o.id <> s.id
      JOIN embeddings eo ON eo.node_id = o.id
     WHERE s.id = $1 AND s.status = 'active'
       AND (es.vector <=> eo.vector) <= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'link' AND p.status = 'pending' AND p.context = s.context
               AND p.target_refs @> ARRAY[s.id, o.id]
               AND p.target_refs <@ ARRAY[s.id, o.id])
     ORDER BY sim DESC LIMIT $3
""".format(bound_o=agent_binding_sql("o"))
_TRGM_NODE_SQL = """
    SELECT o.id AS other_id, o.title AS other_title, o.kind AS other_kind,
           {bound_o} AS other_bound,
           similarity(s.title, o.title) AS sim
      FROM nodes s
      JOIN nodes o ON o.context = s.context AND o.status = 'active' AND o.id <> s.id
     WHERE s.id = $1 AND s.status = 'active'
       AND similarity(s.title, o.title) >= $2
       AND NOT EXISTS (
            SELECT 1 FROM proposals p
             WHERE p.action_type = 'link' AND p.status = 'pending' AND p.context = s.context
               AND p.target_refs @> ARRAY[s.id, o.id]
               AND p.target_refs <@ ARRAY[s.id, o.id])
     ORDER BY sim DESC LIMIT $3
""".format(bound_o=agent_binding_sql("o"))


async def scan_candidates_for_node(
    pool: asyncpg.Pool, *, node_id, sim_threshold: float = MERGE_SIM_THRESHOLD,
    title_threshold: float = TITLE_MERGE_THRESHOLD, limit: int = 25,
) -> list[Candidate]:
    """Near-duplicate candidates for a SINGLE node (event-trigger path). Returns
    [] if the node is gone/inactive/secret/bound. Older node (smaller uuid7) is
    the merge target; secret and bound peers, and a skill paired with a
    non-skill node, are excluded."""
    async with pool.acquire() as conn:
        s = await conn.fetchrow(
            f"SELECT id, title, kind, status, {agent_binding_sql()} AS bound "
            "FROM nodes WHERE id = $1", node_id)
        if (s is None or s["status"] != "active" or is_secret_kind(s["kind"])
                or s["bound"]):  # a bound node is never merged (ADR-AZ 06aca125)
            return []
        emb = await conn.fetch(_EMBED_NODE_SQL, node_id, 1.0 - sim_threshold, limit)
        trg = await conn.fetch(_TRGM_NODE_SQL, node_id, title_threshold, limit)

    seen: dict[tuple, Candidate] = {}
    sid, stitle = str(s["id"]), s["title"]

    def _add(r, via: str) -> None:
        if is_secret_kind(r["other_kind"]) or r["other_bound"] or (
                is_skill_kind(s["kind"]) != is_skill_kind(r["other_kind"])):
            return
        oid, otitle = str(r["other_id"]), r["other_title"]
        # older (smaller uuid7) = into (merge target), newer = from
        if sid < oid:
            into_id, from_id, into_title, from_title = sid, oid, stitle, otitle
        else:
            into_id, from_id, into_title, from_title = oid, sid, otitle, stitle
        # Series-neighbours (dated reports, version chains) are not duplicates —
        # skip regardless of similarity signal (ADR 2026-08-01, Entscheidung 2).
        if is_series_pair(into_title, from_title):
            _log.debug("consolidation: skipping series pair %r / %r",
                       into_title, from_title)
            return
        key = (into_id, from_id)
        sim = max(0.0, min(1.0, float(r["sim"])))
        cur = seen.get(key)
        if cur is None or sim > cur.confidence:
            seen[key] = Candidate(into_id=into_id, from_id=from_id,
                                  into_title=into_title, from_title=from_title,
                                  confidence=sim, via=via)

    for r in emb:
        _add(r, "embedding")
    for r in trg:
        _add(r, "title")
    return sorted(seen.values(), key=lambda c: c.confidence, reverse=True)[:limit]


async def run_consolidation_for_node(
    pool: asyncpg.Pool, *, node_id, context: str, sim_threshold: float = MERGE_SIM_THRESHOLD,
    title_threshold: float = TITLE_MERGE_THRESHOLD, config: GovernanceConfig = DEFAULT_GOVERNANCE,
) -> list[dict]:
    """Event-trigger entry: scan near-dups of one node and submit merge proposals."""
    candidates = await scan_candidates_for_node(
        pool, node_id=node_id, sim_threshold=sim_threshold,
        title_threshold=title_threshold)
    out: list[dict] = []
    for c in candidates:
        rationale = (f"near-duplicate via {c.via} (sim={c.confidence:.3f}): "
                     f"'{c.from_title}' → '{c.into_title}'")
        prop = await submit_proposal(
            pool, action_type="merge",
            payload={"into_id": c.into_id, "from_id": c.from_id},
            confidence=c.confidence, proposed_by="consolidation",
            target_refs=[c.into_id, c.from_id], context=context,
            rationale=rationale, config=config)
        if prop is not None:  # None: a pending link won the pair (disjointness)
            out.append(prop)
    return out
