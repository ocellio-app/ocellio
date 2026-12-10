# tests/test_retrieval_rerank.py
import httpx
import json
import pytest
from ocellio.retrieval.rrf import SearchHit
from ocellio.retrieval.rerank import rerank_hits


def _hit(uid, lex_rank=None, vec_rank=None):
    return SearchHit(
        node={"id": uid, "title": f"title-{uid}", "body": f"body text {uid}"},
        score=0.1,
        lexical_rank=lex_rank,
        vector_rank=vec_rank,
    )


async def test_rerank_reorders_by_cross_encoder_score():
    h1 = _hit("aaa")
    h2 = _hit("bbb")
    h3 = _hit("ccc")

    call_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content)
        assert request.url.path == "/rerank"
        assert body["query"] == "my query"
        # passages are titles (or title + body)
        assert len(body["passages"]) == 3
        # return scores: third passage ranks highest
        return httpx.Response(200, json={"scores": [0.1, 0.2, 0.9]})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url="http://sidecar:8000", transport=transport)
    result = await rerank_hits([h1, h2, h3], "my query", client=client)
    await client.aclose()

    assert call_count == 1
    assert result[0].node["id"] == "ccc"   # highest cross-encoder score
    assert result[1].node["id"] == "bbb"
    assert result[2].node["id"] == "aaa"


async def test_rerank_preserves_scores_on_sidecar_error():
    """If the sidecar call fails, fall back to the original RRF ordering."""
    h1 = _hit("x1"); h2 = _hit("x2")
    h1.score = 0.9; h2.score = 0.5

    async def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    transport = httpx.MockTransport(failing_handler)
    client = httpx.AsyncClient(base_url="http://sidecar:8000", transport=transport)
    result = await rerank_hits([h1, h2], "query", client=client)
    await client.aclose()

    # Fallback: original order preserved
    assert result[0].node["id"] == "x1"
    assert result[1].node["id"] == "x2"


async def test_rerank_empty_list_returns_empty():
    async def noop(request): return httpx.Response(200, json={"scores": []})
    transport = httpx.MockTransport(noop)
    client = httpx.AsyncClient(base_url="http://sidecar:8000", transport=transport)
    result = await rerank_hits([], "q", client=client)
    await client.aclose()
    assert result == []


async def test_rerank_attaches_reranker_score():
    h = _hit("z1")

    async def handler(request):
        return httpx.Response(200, json={"scores": [0.77]})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url="http://sidecar:8000", transport=transport)
    result = await rerank_hits([h], "q", client=client)
    await client.aclose()
    # The returned SearchHit must carry the reranker score for transparency.
    assert abs(result[0].score - 0.77) < 1e-6
