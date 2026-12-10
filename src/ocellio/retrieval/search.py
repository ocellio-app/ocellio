# src/ocellio/retrieval/search.py
"""Public search + retrieve API — hybrid lexical+vector with RRF and optional reranking.

Locked contract (ROADMAP §3):
  search(pool, embedder, query, *, contexts, kinds, limit, rerank, reranker)
  - contexts: list[str] | None  (multi-context, ANY semantics)
  - reranker: injected callable (hits, query) -> list[SearchHit]; default is
    a sidecar-backed reranker built lazily from settings.sidecar_url
  - No scope parameter — enforcement lives in S2-D (maps Scope -> contexts/kinds)

  retrieve(...) -> RetrieveResult with .hits and .context_text

Secret exclusion is enforced inside lexical_search and vector_search (failure-
closed at each layer); search() does not need an additional pass.
"""
from __future__ import annotations

import asyncio
import logging
import asyncpg
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from ocellio.embed.client import Embedder
from ocellio.retrieval.rrf import SearchHit, rrf_fuse
from ocellio.retrieval.lexical import lexical_search
from ocellio.retrieval.vector import vector_search


# How many candidates each sub-search fetches before fusion.
# Larger than the final `limit` so fusion + reranking have enough headroom.
_CANDIDATE_MULTIPLIER = 3
_DEFAULT_CANDIDATES = 30

_log = logging.getLogger("ocellio.retrieval.search")


@dataclass
class RetrieveResult:
    """Return type of retrieve() — hits + a RAG-ready context string.

    Attributes:
        hits:         Ranked list of SearchHit instances.
        context_text: Numbered list of title+body entries, ready for RAG prompts.
    """
    hits: list[SearchHit]
    context_text: str


def _build_default_reranker(sidecar_url: str):
    """Build a sidecar-backed reranker callable from a URL.

    The callable is an async function (hits, query) -> list[SearchHit] that
    POSTs to sidecar /rerank.  A new httpx.AsyncClient is created per call
    and closed afterwards.  This is acceptable because the cross-encoder
    inference is the expensive work; the HTTP round-trip overhead is negligible.
    """
    import httpx
    from ocellio.retrieval.rerank import rerank_hits

    async def reranker(hits: list[SearchHit], query: str) -> list[SearchHit]:
        async with httpx.AsyncClient(base_url=sidecar_url, timeout=30.0) as client:
            return await rerank_hits(hits, query, client=client)

    return reranker


async def search(
    pool: asyncpg.Pool,
    embedder: Embedder,
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 10,
    rerank: bool = True,
    reranker: Callable[..., Awaitable[list[SearchHit]]] | None = None,
    rerank_top_k: int | None = None,
) -> list[SearchHit]:
    """Hybrid search: lexical + vector → RRF(k=60) → optional cross-encoder rerank.

    Secret nodes are excluded by lexical_search and vector_search independently
    (failure-closed at each layer).  The merged result is trimmed to `limit`
    after optional reranking.

    Args:
        pool:      asyncpg connection pool.
        embedder:  Embedder instance for query embedding (used by vector_search).
        query:     The user query string.
        contexts:  Optional list of context strings — filters n.context = ANY(contexts).
                   None means no context filter (all contexts visible).
        kinds:     Optional list of node kinds to restrict results.
        limit:     Maximum number of hits to return.
        rerank:    If True, apply cross-encoder reranking after RRF fusion.
        reranker:  Injected async callable (hits, query) -> list[SearchHit].
                   When None and rerank=True, a sidecar-backed reranker is built
                   from settings.sidecar_url.  Tests inject a fake here — do NOT
                   read embedder._base (private, absent on StubEmbedder).

    Returns:
        list[SearchHit] ordered by score descending, length <= limit.
    """
    if not query.strip():
        return []

    candidates = max(limit * _CANDIDATE_MULTIPLIER, _DEFAULT_CANDIDATES)

    lex_hits, vec_result = await asyncio.gather(
        lexical_search(pool, query, contexts=contexts, kinds=kinds,
                       limit=candidates),
        vector_search(pool, embedder, query, contexts=contexts, kinds=kinds,
                      limit=candidates),
        return_exceptions=True,
    )
    # Fail-open: a lexical failure is fatal, but if vector search fails (e.g. the
    # embedding sidecar is down or cold-starting), degrade to lexical-only rather
    # than raising a 500 — search stays usable during a sidecar outage.
    if isinstance(lex_hits, BaseException):
        raise lex_hits
    vec_hits = [] if isinstance(vec_result, BaseException) else vec_result

    fused = rrf_fuse(lex_hits, vec_hits, k=60)

    if rerank and fused:
        if reranker is None:
            from ocellio.settings import settings
            reranker = _build_default_reranker(settings.sidecar_url)
        # limit*2 is the tiered latency cap for cross-encoder input (§7/§10).
        # A caller that overfetches for post-filtering passes rerank_top_k to
        # keep the cross-encoder bounded to its own (smaller) limit.
        top_k = rerank_top_k if rerank_top_k is not None else limit * 2
        fused = await reranker(fused[:top_k], query)

    result = fused[:limit]
    await _record_co_retrieval_best_effort(pool, result)
    return result


async def _record_co_retrieval_best_effort(pool: asyncpg.Pool, hits: list[SearchHit]) -> None:
    """S3-D signal: log which nodes this search returned together (gated, OFF by
    default). STRICTLY best-effort — any failure is swallowed so recording can never
    break or slow a real query into an error."""
    if len(hits) < 2:
        return
    from ocellio.settings import settings
    if not settings.curator_retrieval_feedback_enabled:
        return
    try:
        from ocellio.retrieval.feedback import record_co_retrieval
        pairs = [(h.node["id"], h.node.get("context")) for h in hits if h.node.get("context")]
        await record_co_retrieval(pool, pairs, top_k=settings.curator_retrieval_topk)
    except Exception:  # noqa: BLE001 — signal recording must never surface to the caller
        _log.warning("co-retrieval recording failed (ignored)", exc_info=True)


async def retrieve(
    pool: asyncpg.Pool,
    embedder: Embedder,
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 10,
    rerank: bool = True,
    reranker: Callable[..., Awaitable[list[SearchHit]]] | None = None,
) -> RetrieveResult:
    """RAG helper: search + format context_text.

    Returns a RetrieveResult with:
        .hits:         list[SearchHit] (the search results)
        .context_text: numbered list of title+body entries, ready for RAG prompts.

    Secret nodes are absent (excluded upstream by lexical_search / vector_search).

    Args: same as search().
    """
    hits = await search(
        pool, embedder, query,
        contexts=contexts, kinds=kinds,
        limit=limit, rerank=rerank, reranker=reranker,
    )

    lines: list[str] = []
    for i, h in enumerate(hits, 1):
        title = h.node.get("title") or ""
        body = h.node.get("body") or ""
        entry = f"[{i}] {title}"
        if body:
            entry += f"\n{body}"
        lines.append(entry)

    return RetrieveResult(hits=hits, context_text="\n\n".join(lines))
