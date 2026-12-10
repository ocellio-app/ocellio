# tests/test_retrieval_search.py
"""Integration tests for search() + retrieve() public API.

All tests use:
  - StubEmbedder (no real model loaded)
  - A fake injected reranker callable (no running sidecar)
  - Real Postgres (testcontainers pgvector/pgvector:pg16)

Locked contract (ROADMAP §3 overrides plan):
  search(pool, embedder, query, *, contexts: list[str] | None = None,
         kinds: list[str] | None = None, limit: int = 10,
         rerank: bool = True, reranker=None) -> list[SearchHit]
  contexts filters n.context = ANY($contexts)
  reranker is an injected callable (tests inject a fake, not an httpx client)
  retrieve(...) -> RetrieveResult with .hits and .context_text
"""
import pytest
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.embed.client import StubEmbedder
from ocellio.embed.worker import run_once
from ocellio.retrieval.search import search, retrieve, RetrieveResult
from ocellio.retrieval.rrf import SearchHit


async def _node(pool, title, body=None, kind=None, context="dev"):
    return await create_node(
        pool, CreateNode(title=title, body=body, kind=kind, context=context),
        actor="t")


def _fake_reranker():
    """Identity reranker — preserves RRF ordering (scores descend by rank)."""
    async def reranker(hits: list[SearchHit], query: str) -> list[SearchHit]:
        return [
            SearchHit(
                node=h.node,
                score=1.0 - i * 0.01,
                lexical_rank=h.lexical_rank,
                vector_rank=h.vector_rank,
            )
            for i, h in enumerate(hits)
        ]
    return reranker


async def test_search_returns_searchhits(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Knowledge graph fundamentals")
    await run_once(pool, emb)
    hits = await search(pool, emb, "knowledge graph",
                        rerank=True, reranker=_fake_reranker())
    assert len(hits) >= 1
    assert all(isinstance(h, SearchHit) for h in hits)


async def test_search_without_rerank(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Event sourcing pattern")
    await run_once(pool, emb)
    hits = await search(pool, emb, "event sourcing", rerank=False)
    assert len(hits) >= 1


async def test_search_fails_open_when_embedder_down(pool):
    """If the embedding sidecar is down (embedder.embed raises), search must
    degrade to lexical-only rather than 500ing."""
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Postgres vacuum tuning guide")
    await run_once(pool, emb)  # node is lexically findable

    class DownEmbedder(StubEmbedder):
        async def embed(self, texts):
            raise RuntimeError("sidecar unavailable")

    hits = await search(pool, DownEmbedder(dim=1024), "postgres vacuum",
                        rerank=False)
    assert len(hits) >= 1  # lexical hit still returned despite vector failure


async def test_search_secret_excluded(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Vault master password", kind="secret")
    await _node(pool, "Vault master password", kind="Secret")  # cased variant
    await _node(pool, "Password manager guide")
    await run_once(pool, emb)   # run_once itself skips secrets
    hits = await search(pool, emb, "password", rerank=True,
                        reranker=_fake_reranker())
    titles = [h.node["title"] for h in hits]
    assert "Vault master password" not in titles


async def test_search_contexts_filter(pool):
    """contexts list filters to only nodes in those contexts."""
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Dev concept alpha", context="dev")
    await _node(pool, "Prod concept alpha", context="prod")
    await run_once(pool, emb)
    hits = await search(pool, emb, "concept alpha",
                        contexts=["dev"], rerank=False)
    contexts_found = {h.node["context"] for h in hits}
    assert contexts_found == {"dev"}


async def test_search_contexts_multi(pool):
    """contexts list can include multiple values (ANY semantics)."""
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Dev item alpha", context="dev")
    await _node(pool, "Staging item alpha", context="staging")
    await _node(pool, "Prod item alpha", context="prod")
    await run_once(pool, emb)
    hits = await search(pool, emb, "item alpha",
                        contexts=["dev", "staging"], rerank=False)
    contexts_found = {h.node["context"] for h in hits}
    assert contexts_found <= {"dev", "staging"}
    assert "prod" not in contexts_found


async def test_search_limit(pool):
    emb = StubEmbedder(dim=1024)
    for i in range(8):
        await _node(pool, f"Article {i} about retrieval")
    await run_once(pool, emb)
    hits = await search(pool, emb, "article retrieval", limit=3, rerank=False)
    assert len(hits) == 3


async def test_search_empty_query_returns_empty(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Some node")
    await run_once(pool, emb)
    hits = await search(pool, emb, "   ", rerank=False)
    assert hits == []


async def test_retrieve_returns_retrieve_result(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Hybrid search overview",
                body="Combining lexical and vector approaches.")
    await run_once(pool, emb)
    result = await retrieve(pool, emb, "hybrid search", rerank=False)
    assert isinstance(result, RetrieveResult)
    assert len(result.hits) >= 1
    assert "Hybrid search overview" in result.context_text


async def test_retrieve_context_text_omits_secrets(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Top secret key", kind="secret")
    await _node(pool, "Retrieval systems overview")
    await run_once(pool, emb)
    result = await retrieve(pool, emb, "secret key retrieval", rerank=False)
    assert "Top secret key" not in result.context_text


async def test_retrieve_context_text_format(pool):
    """context_text is a numbered list of title+body entries."""
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Search concepts",
                body="Vector and lexical methods combined.")
    await run_once(pool, emb)
    result = await retrieve(pool, emb, "search concepts", rerank=False)
    # Expect "[1] Search concepts" somewhere in the text
    assert "[1]" in result.context_text
    assert "Search concepts" in result.context_text


async def test_search_rerank_reorders(pool):
    """Reranker output order propagates through search(), overriding RRF order.

    Creates 4 distinct matching nodes, runs search() with a fake reranker that
    assigns scores in reverse-candidate order, then asserts the returned hits
    match the reranker's ordering rather than the pre-rerank RRF ordering.
    """
    emb = StubEmbedder(dim=1024)
    # Create 4 nodes all matching the same query term so RRF produces a
    # deterministic candidate list.
    labels = ["alpha", "bravo", "charlie", "delta"]
    for label in labels:
        await _node(pool, f"Reorder test node {label}",
                    body="reordertest unique marker")
    await run_once(pool, emb)

    # Capture pre-rerank candidate order so we can assert against it.
    captured: list[SearchHit] = []

    async def reversing_reranker(hits: list[SearchHit], query: str) -> list[SearchHit]:
        """Assigns descending scores to the *reversed* candidate list.

        If RRF order is [A, B, C, D] this reranker returns [D, C, B, A].
        """
        captured.extend(hits)
        n = len(hits)
        return [
            SearchHit(
                node=h.node,
                score=float(n - i),  # reverse-order score
                lexical_rank=h.lexical_rank,
                vector_rank=h.vector_rank,
            )
            for i, h in enumerate(reversed(hits))
        ]

    hits = await search(
        pool, emb, "reordertest unique marker",
        rerank=True, reranker=reversing_reranker,
    )

    # At least 3 results are required to observe ordering.
    assert len(hits) >= 3, f"Expected >=3 hits, got {len(hits)}"

    # The reranker reversed the candidate order; search() must honour it.
    # The first hit returned by search() must be the *last* candidate the
    # reranker received, confirming reranker-determined order was applied.
    assert hits[0].node["id"] == captured[-1].node["id"], (
        "search() did not apply reranker ordering: "
        f"expected {captured[-1].node['id']}, got {hits[0].node['id']}"
    )


# --------------------------------------------------------------------------- #
# S3-D retrieval-feedback hook (gated, best-effort)
# --------------------------------------------------------------------------- #
async def _co_count(pool):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM co_retrieval")


async def test_search_records_co_retrieval_when_enabled(pool, monkeypatch):
    from ocellio.settings import settings
    monkeypatch.setattr(settings, "curator_retrieval_feedback_enabled", True)
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Coretrieval marker alpha")
    await _node(pool, "Coretrieval marker bravo")
    await run_once(pool, emb)
    hits = await search(pool, emb, "coretrieval marker", rerank=False)
    assert len(hits) >= 2
    assert await _co_count(pool) >= 1   # the pair was recorded


async def test_search_does_not_record_when_disabled(pool, monkeypatch):
    from ocellio.settings import settings
    monkeypatch.setattr(settings, "curator_retrieval_feedback_enabled", False)
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Disabled marker alpha")
    await _node(pool, "Disabled marker bravo")
    await run_once(pool, emb)
    await search(pool, emb, "disabled marker", rerank=False)
    assert await _co_count(pool) == 0   # gated off → nothing recorded


async def test_search_survives_recording_failure(pool, monkeypatch):
    """A failure in the best-effort recorder must never break the search response."""
    from ocellio.settings import settings
    monkeypatch.setattr(settings, "curator_retrieval_feedback_enabled", True)

    async def _boom(*a, **k):
        raise RuntimeError("co_retrieval write blew up")
    monkeypatch.setattr("ocellio.retrieval.feedback.record_co_retrieval", _boom)

    emb = StubEmbedder(dim=1024)
    await _node(pool, "Resilient marker alpha")
    await _node(pool, "Resilient marker bravo")
    await run_once(pool, emb)
    hits = await search(pool, emb, "resilient marker", rerank=False)
    assert len(hits) >= 2   # search still returns despite the recorder exploding
