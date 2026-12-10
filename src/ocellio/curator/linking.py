"""Auto-Linking / Emergence mechanic (S3-B).

Proposes an edge between two semantically-related but **unlinked** nodes. Candidate
pairs are found by embedding cosine inside a BAND: similar enough to be related
(`link_min`) but below the consolidation merge threshold (`merge_thresh`), so the
link band and the S3-A merge band are disjoint — a pair is never both a merge and a
link candidate. Title trigram is deliberately NOT used: it is a *duplication* signal
(S3-A), not a relatedness signal.

The proposed edge uses a weak, honest `mentions` label (never a `relates_to`
catch-all). The label lives in the proposal payload, so a later LLM relation-namer
(S3-B+) can overwrite it — and drop weak candidates — before the proposal is applied,
with no schema change. Governance stays conservative: every proposal is staged.

Node-scoped (event-trigger path): finds links for the ONE just-(re)embedded node.
"""
import logging
from dataclasses import dataclass

import asyncpg

from ocellio.auth.scope import is_secret_kind
from ocellio.curator import proposals as _p
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig
from ocellio.curator.relation_namer import BASE_RELATIONS, RelationNamer
from ocellio.curator.service import submit_proposal
from ocellio.curator.thresholds import LINK_MIN, MERGE_SIM_THRESHOLD, TITLE_MERGE_THRESHOLD

_log = logging.getLogger("ocellio.curator.linking")

# Weak, honest default — used when no namer runs (disabled) or the namer has no
# opinion (error/timeout/malformed). NOT a `relates_to` catch-all.
DEFAULT_LINK_LABEL = "mentions"

# Bound the LLM calls per node. Latency matters because the worker holds its claim
# transaction while a node is processed; the worker also forces batch=1 when a namer
# is active, so the worst-case held-txn window is _MAX_LLM_CALLS_PER_NODE × llm_timeout
# for ONE node, not multiplied by the batch. The band is narrow/node-scoped, so this
# is a rarely-hit safety ceiling. Candidates beyond it fall back to mechanical 'mentions'.
_MAX_LLM_CALLS_PER_NODE = 6


@dataclass(frozen=True)
class LinkCandidate:
    src_id: str       # deterministic: smaller uuid7 = src
    dst_id: str
    src_title: str
    dst_title: str
    confidence: float  # cosine similarity in [link_min, merge_thresh)
    src_kind: str | None = None
    dst_kind: str | None = None


# Band scan for ONE node: related (cosine >= link_min) but not a duplicate
# (cosine < merge_thresh), not a title near-dup (trgm < merge_title_thresh — else
# it is a CONSOLIDATION merge candidate, not a link), and not already joined by an
# active edge either way. Distance d = 1 - cosine, so: d <= 1-link_min AND d > 1-merge_thresh.
# The title condition makes the link band disjoint from BOTH consolidation paths
# (embedding >= merge_thresh AND title trgm >= merge_title_thresh), so a pair can
# never get both a merge and a link proposal. Thresholds come from a shared module
# (curator.thresholds) so both axes stay coupled to consolidation's merge bands.
# DISJOINTNESS (symmetric to consolidation.py's pending-link guard): band membership
# is time-varying — a re-embed can drift a merge-band pair down into the link band
# while its merge proposal persists — so ALSO exclude any pair that already holds a
# PENDING merge proposal. Context-scoped (pm.context = s.context): a proposal in a
# DIFFERENT context must never suppress a link here.
# INVARIANT (this is node-scoped only, matching the trigger path): a future
# whole-context linker MUST carry this same title gate + pending-merge guard or
# disjointness silently breaks.
_BAND_SQL = """
    SELECT o.id AS other_id, o.title AS other_title, o.kind AS other_kind,
           1.0 - (es.vector <=> eo.vector) AS sim
      FROM nodes s
      JOIN embeddings es ON es.node_id = s.id
      JOIN nodes o ON o.context = s.context AND o.status = 'active' AND o.id <> s.id
      JOIN embeddings eo ON eo.node_id = o.id
     WHERE s.id = $1 AND s.status = 'active'
       AND (es.vector <=> eo.vector) <= $2
       AND (es.vector <=> eo.vector) >  $3
       AND similarity(s.title, o.title) < $4
       AND NOT EXISTS (
            SELECT 1 FROM edges e
             WHERE e.valid_to IS NULL
               AND ((e.src_id = s.id AND e.dst_id = o.id)
                 OR (e.src_id = o.id AND e.dst_id = s.id)))
       AND NOT EXISTS (
            SELECT 1 FROM proposals pm
             WHERE pm.action_type = 'merge' AND pm.status = 'pending'
               AND pm.context = s.context
               AND pm.target_refs @> ARRAY[s.id, o.id]
               AND pm.target_refs <@ ARRAY[s.id, o.id])
     ORDER BY sim DESC LIMIT $5
"""


async def scan_link_candidates_for_node(
    pool: asyncpg.Pool, *, node_id, link_min: float = LINK_MIN,
    merge_thresh: float = MERGE_SIM_THRESHOLD, merge_title_threshold: float = TITLE_MERGE_THRESHOLD,
    limit: int = 25,
) -> list[LinkCandidate]:
    """Near-but-not-duplicate, unlinked peers of a SINGLE node. Returns [] if the
    node is gone/inactive/secret or has no embedding; secret peers are excluded.
    Pairs whose titles are a consolidation merge candidate (trgm >=
    merge_title_threshold) are excluded so they are never both merged and linked."""
    async with pool.acquire() as conn:
        s = await conn.fetchrow(
            "SELECT id, title, kind, status FROM nodes WHERE id = $1", node_id)
        if s is None or s["status"] != "active" or is_secret_kind(s["kind"]):
            return []
        rows = await conn.fetch(
            _BAND_SQL, node_id, 1.0 - link_min, 1.0 - merge_thresh,
            merge_title_threshold, limit)

    sid, stitle, skind = str(s["id"]), s["title"], s["kind"]
    seen: dict[tuple, LinkCandidate] = {}
    for r in rows:
        if is_secret_kind(r["other_kind"]):
            continue
        oid, otitle, okind = str(r["other_id"]), r["other_title"], r["other_kind"]
        # deterministic direction: smaller uuid7 = src (so either endpoint's
        # trigger yields the same directed proposal)
        if sid < oid:
            src_id, dst_id = sid, oid
            src_title, dst_title, src_kind, dst_kind = stitle, otitle, skind, okind
        else:
            src_id, dst_id = oid, sid
            src_title, dst_title, src_kind, dst_kind = otitle, stitle, okind, skind
        key = (src_id, dst_id)
        sim = max(0.0, min(1.0, float(r["sim"])))
        cur = seen.get(key)
        if cur is None or sim > cur.confidence:
            seen[key] = LinkCandidate(
                src_id=src_id, dst_id=dst_id, src_title=src_title,
                dst_title=dst_title, confidence=sim, src_kind=src_kind, dst_kind=dst_kind)
    return sorted(seen.values(), key=lambda c: c.confidence, reverse=True)[:limit]


async def _relation_vocab(pool: asyncpg.Pool, limit: int = 20) -> list[str]:
    """Base relation set unioned with the most-used learned relations
    (schema_registry scope='relation'), best-effort. `relates_to` is excluded."""
    learned: list[str] = []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT name FROM schema_registry WHERE scope = 'relation' "
                "ORDER BY observed_count DESC LIMIT $1", limit)
        learned = [r["name"] for r in rows]
    except Exception as exc:  # noqa: BLE001 — base set alone suffices
        _log.warning("relation vocab fetch failed: %r", exc)
    out: list[str] = []
    for lbl in (*BASE_RELATIONS, *learned):
        if lbl and lbl != "relates_to" and lbl not in out:
            out.append(lbl)
    return out


def _weak_rationale(c: LinkCandidate) -> str:
    return (f"semantically related (sim={c.confidence:.3f}) — suggested weak "
            f"'{DEFAULT_LINK_LABEL}' link; refine the relation on approval: "
            f"'{c.src_title}' → '{c.dst_title}'")


async def run_linking_for_node(
    pool: asyncpg.Pool, *, node_id, context: str, link_min: float = LINK_MIN,
    merge_thresh: float = MERGE_SIM_THRESHOLD,
    merge_title_threshold: float = TITLE_MERGE_THRESHOLD,
    namer: RelationNamer | None = None, max_llm_calls: int = _MAX_LLM_CALLS_PER_NODE,
    config: GovernanceConfig = DEFAULT_GOVERNANCE, auto_threshold: float | None = None,
) -> list[dict]:
    """Event-trigger entry: scan unlinked related peers of one node and submit a link
    proposal per pair (deduped via target_refs set). Direction is deterministic
    (smaller uuid7 = src) in v1.

    Without a `namer`: a weak mechanical `mentions` link (today's behaviour). With a
    `namer` (opt-in), per pair:
      - an already-named pending proposal -> left as-is (no re-call; stable label);
      - confident no-link                 -> DROP, and RETRACT any pending weak link;
      - a returned label                  -> create it, or UPGRADE a pending mechanical
                                             'mentions' for the pair in place;
      - namer error / over the cap        -> fall soft to mechanical 'mentions'.
    Only the first `max_llm_calls` candidates (confidence-sorted) are named; the tail
    falls back to mechanical 'mentions' (so over-cap candidates are never dropped).

    `auto_threshold` (ADR 2026-08-01, settings-driven): when set (auto-apply active),
    candidates BELOW it are DROPPED here — never staged (a sub-threshold weak link is
    not worth a human decision nor an auto-apply). At/above it, candidates flow
    unchanged through submit_proposal, whose route() then auto-applies them (`config`
    must carry the matching `link` threshold). None = legacy: stage every band
    candidate. Applies to both the mechanical and the namer path."""
    candidates = await scan_link_candidates_for_node(
        pool, node_id=node_id, link_min=link_min, merge_thresh=merge_thresh,
        merge_title_threshold=merge_title_threshold)
    if auto_threshold is not None:
        kept = []
        for c in candidates:
            if c.confidence < auto_threshold:
                _log.debug("linking: dropping sub-threshold candidate %s→%s "
                           "(sim=%.3f < auto_threshold=%.3f) — not staged",
                           c.src_id, c.dst_id, c.confidence, auto_threshold)
            else:
                kept.append(c)
        candidates = kept
    out: list[dict] = []

    if namer is None:  # disabled path — byte-identical to the mechanical linker
        for c in candidates:
            prop = await submit_proposal(
                pool, action_type="link",
                payload={"src_id": c.src_id, "dst_id": c.dst_id, "label": DEFAULT_LINK_LABEL},
                confidence=c.confidence, proposed_by="linking",
                target_refs=[c.src_id, c.dst_id], context=context,
                rationale=_weak_rationale(c), config=config)
            if prop is not None:  # None: a pending merge won the pair (disjointness)
                out.append(prop)
        return out

    vocab = await _relation_vocab(pool) if candidates else []
    for i, c in enumerate(candidates):
        refs = [c.src_id, c.dst_id]
        existing = await _p.find_pending(
            pool, action_type="link", target_refs=refs, context=context)
        if existing is not None and existing["proposed_by"] == "linking-llm":
            out.append(existing)            # already named → stable, skip the re-call
            continue
        res = None
        if i < max_llm_calls:
            try:
                res = await namer.name(
                    src_title=c.src_title, dst_title=c.dst_title,
                    src_kind=c.src_kind, dst_kind=c.dst_kind,
                    candidate_labels=vocab, confidence=c.confidence)
            except Exception as exc:  # noqa: BLE001 — fail soft to mechanical mentions
                _log.warning("relation namer failed (%s→%s): %r", c.src_id, c.dst_id, exc)
        if res is not None and not res.link:
            # confident no-link → drop; retract any weak link already staged for the pair
            if existing is not None:
                await _p.set_decided(pool, existing["id"], "rejected", "linking-llm")
            continue
        if res is not None:  # the LLM made a positive decision (res.link is True)
            label = res.label or DEFAULT_LINK_LABEL
            rationale = (f"LLM-named relation '{label}' (cosine={c.confidence:.3f}, "
                         f"llm={res.llm_confidence:.2f}): '{c.src_title}' → '{c.dst_title}'")
            payload = {"src_id": c.src_id, "dst_id": c.dst_id, "label": label,
                       "named_by": "llm", "llm_confidence": res.llm_confidence}
            proposed_by = "linking-llm"
        else:                # namer error or over the cap → mechanical fallback
            label, rationale, proposed_by = DEFAULT_LINK_LABEL, _weak_rationale(c), "linking"
            payload = {"src_id": c.src_id, "dst_id": c.dst_id, "label": DEFAULT_LINK_LABEL}

        if existing is None:
            prop = await submit_proposal(
                pool, action_type="link", payload=payload, confidence=c.confidence,
                proposed_by=proposed_by, target_refs=refs, context=context,
                rationale=rationale, config=config)
            if prop is not None:  # None: a pending merge won the pair (disjointness)
                out.append(prop)
        elif res is not None and existing["payload"].get("label") != label:
            out.append(await _p.relabel_pending(  # upgrade stale mechanical 'mentions'
                pool, existing["id"], payload=payload,
                proposed_by=proposed_by, rationale=rationale))
        else:
            out.append(existing)
    return out
