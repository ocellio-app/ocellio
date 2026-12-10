# tests/test_embedder_client.py
import pytest
from ocellio.embed.client import Embedder, StubEmbedder


async def test_stub_embedder_shape():
    emb = StubEmbedder(dim=1024)
    vecs = await emb.embed(["hello", "world"])
    assert len(vecs) == 2
    assert all(len(v) == 1024 for v in vecs)
    assert emb.model == "stub"
    assert emb.dim == 1024


async def test_stub_embedder_is_deterministic():
    emb = StubEmbedder(dim=8)
    assert await emb.embed(["x"]) == await emb.embed(["x"])
    assert await emb.embed(["x"]) != await emb.embed(["y"])


def test_stub_satisfies_protocol():
    assert isinstance(StubEmbedder(dim=8), Embedder)


import httpx
from ocellio.embed.client import HttpEmbedder


async def test_http_embedder_posts_and_parses():
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/embed"
        import json as _j
        body = _j.loads(request.content)
        assert body["texts"] == ["a", "b"]
        return httpx.Response(200, json={
            "model": "bge-m3", "dim": 3,
            "vectors": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]})

    transport = httpx.MockTransport(handler)
    emb = HttpEmbedder("http://sidecar:8000", transport=transport)
    vecs = await emb.embed(["a", "b"])
    assert vecs == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    assert emb.model == "bge-m3"
    assert emb.dim == 1024  # configured expectation, not per-call
