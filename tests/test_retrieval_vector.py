import pytest
from ocellio.core.nodes import create_node, archive_node
from ocellio.domain.events import CreateNode
from ocellio.embed.client import StubEmbedder
from ocellio.embed.worker import run_once
from ocellio.retrieval.vector import vector_search


async def _node(pool, title, body=None, kind=None):
    return await create_node(
        pool, CreateNode(title=title, body=body, kind=kind, context="dev"),
        actor="t")


async def test_vector_search_returns_embedded_nodes(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Neural network architecture")
    await _node(pool, "Database indexing strategies")
    await run_once(pool, emb)
    hits = await vector_search(pool, emb, "neural network", limit=10)
    # At least one result.  StubEmbedder is deterministic so the query vector
    # for "neural network" is closest to the node whose text hashes similarly.
    assert len(hits) >= 1
    for h in hits:
        assert "node" in h and "score" in h
        assert 0.0 <= h["score"] <= 1.0


async def test_vector_search_excludes_unembedded(pool):
    emb = StubEmbedder(dim=1024)
    await _node(pool, "Unembedded node")
    # Do NOT call run_once — no embeddings row exists.
    hits = await vector_search(pool, emb, "unembedded node", limit=10)
    assert hits == []


async def test_vector_search_excludes_secret_kind(pool):
    emb = StubEmbedder(dim=1024)
    n = await _node(pool, "API key material", kind="secret")
    await run_once(pool, emb)
    # run_once itself skips secrets, so embeddings row should not exist,
    # but vector_search must also exclude at the SQL level (defence in depth).
    hits = await vector_search(pool, emb, "API key", limit=10)
    titles = [h["node"]["title"] for h in hits]
    assert "API key material" not in titles


async def test_vector_search_excludes_archived(pool):
    emb = StubEmbedder(dim=1024)
    n = await _node(pool, "Archived vector node")
    await run_once(pool, emb)
    await archive_node(pool, n["id"], expected_version=1, actor="t")
    hits = await vector_search(pool, emb, "archived vector node", limit=10)
    assert hits == []


async def test_vector_search_limit_respected(pool):
    emb = StubEmbedder(dim=1024)
    for i in range(5):
        await _node(pool, f"Document number {i}")
    await run_once(pool, emb)
    hits = await vector_search(pool, emb, "document", limit=3)
    assert len(hits) <= 3
