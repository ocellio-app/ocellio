# src/ocellio/retrieval/rrf.py
"""Reciprocal Rank Fusion (RRF) over lexical and vector ranked lists.

Pure function — no I/O.  k=60 is the default (matches S2-B contract).
"""
from dataclasses import dataclass
from typing import Any


@dataclass
class SearchHit:
    """Canonical result type for the public search API.

    Attributes:
        node:         The node dict (keys: id, kind, title, body, context, …).
        score:        RRF score (pre-rerank) or cross-encoder score (post-rerank).
        lexical_rank: 1-based position in lexical list; None if absent.
        vector_rank:  1-based position in vector list; None if absent.
    """
    node: dict[str, Any]
    score: float
    lexical_rank: int | None = None
    vector_rank: int | None = None


def rrf_fuse(
    lex_hits: list[dict],
    vec_hits: list[dict],
    *,
    k: int = 60,
) -> list[SearchHit]:
    """Reciprocal Rank Fusion over two ranked lists.

    Each list is a sequence of dicts with a "node" key containing an "id"
    field (as returned by lexical_search / vector_search).  Returns a merged
    list of SearchHit ordered by RRF score descending.

    RRF(d) = Σ_r  1 / (k + rank_r(d))
    where rank_r is 1-based position; absent documents contribute 0.

    Args:
        lex_hits: Lexical search results (list of {"node": ..., "score": ...}).
        vec_hits: Vector search results (same shape).
        k:        RRF smoothing constant (default 60 per S2-B contract).

    Returns:
        Merged, deduplicated list of SearchHit sorted by RRF score descending.
    """
    # Build id → 1-based rank maps for each list.
    lex_rank: dict[str, int] = {h["node"]["id"]: i + 1
                                 for i, h in enumerate(lex_hits)}
    vec_rank: dict[str, int] = {h["node"]["id"]: i + 1
                                 for i, h in enumerate(vec_hits)}

    # Collect the union of all node ids.
    # Prefer the node dict from lex_hits; fall back to vec_hits for vec-only.
    all_nodes: dict[str, dict] = {}
    for h in lex_hits:
        all_nodes[h["node"]["id"]] = h["node"]
    for h in vec_hits:
        nid = h["node"]["id"]
        if nid not in all_nodes:
            all_nodes[nid] = h["node"]

    results: list[SearchHit] = []
    for nid, node in all_nodes.items():
        lr = lex_rank.get(nid)
        vr = vec_rank.get(nid)
        score = 0.0
        if lr is not None:
            score += 1.0 / (k + lr)
        if vr is not None:
            score += 1.0 / (k + vr)
        results.append(SearchHit(node=node, score=score,
                                 lexical_rank=lr, vector_rank=vr))

    results.sort(key=lambda h: h.score, reverse=True)
    return results
