# src/ocellio/retrieval/rerank.py
"""Cross-encoder reranking via sidecar /rerank endpoint.

The function is injected with an httpx.AsyncClient so tests can supply a
MockTransport without a running sidecar.  On any HTTP error or malformed
response the function falls back to the original RRF ordering (fail-open).
"""
import httpx
from ocellio.retrieval.rrf import SearchHit


def _passage(hit: SearchHit) -> str:
    """Build the passage string sent to the cross-encoder.

    Title (always present) + body (if available), newline-separated."""
    node = hit.node
    parts = [node.get("title") or ""]
    body = node.get("body")
    if body:
        parts.append(body)
    return "\n".join(p for p in parts if p)


async def rerank_hits(
    hits: list[SearchHit],
    query: str,
    *,
    client: httpx.AsyncClient,
) -> list[SearchHit]:
    """Re-order `hits` using the sidecar cross-encoder (/rerank).

    On any HTTP error or unexpected response shape, falls back to the
    original ordering unchanged (fail-open: retrieval degrades gracefully
    rather than raising to the caller).

    The returned SearchHits have `.score` replaced by the cross-encoder
    score so downstream consumers can inspect it.  `lexical_rank` and
    `vector_rank` are preserved unchanged.

    Args:
        hits:   Candidates to rerank (from rrf_fuse).
        query:  The original user query string.
        client: httpx.AsyncClient pointed at the sidecar base URL.
                Tests inject a client with MockTransport.

    Returns:
        A new list of SearchHit instances sorted by cross-encoder score
        descending.  On sidecar failure the original list is returned as-is.
    """
    if not hits:
        return []

    passages = [_passage(h) for h in hits]
    try:
        resp = await client.post("/rerank",
                                 json={"query": query, "passages": passages})
        resp.raise_for_status()
        scores: list[float] = resp.json()["scores"]
        if len(scores) != len(hits):
            # Malformed response — fall back to RRF ordering.
            return hits
    except Exception:
        # Network error, 5xx, timeout — fall back to RRF ordering.
        return hits

    reranked = [
        SearchHit(
            node=h.node,
            score=float(s),
            lexical_rank=h.lexical_rank,
            vector_rank=h.vector_rank,
        )
        for h, s in zip(hits, scores)
    ]
    reranked.sort(key=lambda h: h.score, reverse=True)
    return reranked
