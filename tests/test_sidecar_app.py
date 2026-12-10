# tests/test_sidecar_app.py
import sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

# Make the sidecar package importable from the main test run.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sidecar" / "src"))
from ocellio_sidecar.app import create_app  # noqa: E402


class FakeEncoder:
    def embed(self, texts):
        return [[float(len(t))] * 1024 for t in texts]

    def rerank(self, query, passages):
        return [float(len(query) - len(p)) for p in passages]


@pytest.fixture
def client():
    return TestClient(create_app(FakeEncoder()))


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["warm"] is True


def test_embed_contract(client):
    r = client.post("/embed", json={"texts": ["ab", "cde"]})
    body = r.json()
    assert body["model"] == "bge-m3" and body["dim"] == 1024
    assert len(body["vectors"]) == 2 and len(body["vectors"][0]) == 1024


def test_rerank_contract(client):
    r = client.post("/rerank", json={"query": "qq", "passages": ["a", "bb"]})
    assert r.json()["scores"] == [1.0, 0.0]


class EmbedOnlyEncoder:
    """Mirrors a BGEEncoder built with enable_rerank=false: embeds, but rerank
    returns [] so the retrieval path falls back to RRF order."""
    def embed(self, texts):
        return [[1.0] * 1024 for _ in texts]

    def rerank(self, query, passages):
        return []


def test_embed_only_rerank_returns_empty():
    c = TestClient(create_app(EmbedOnlyEncoder()))
    assert c.post("/embed", json={"texts": ["x"]}).json()["dim"] == 1024
    # Embed-only: /rerank yields no scores → caller (rerank_hits) keeps RRF order.
    assert c.post("/rerank", json={"query": "q", "passages": ["a", "b"]}).json()["scores"] == []


def test_embed_rejects_oversized_batch(client):
    # More items than max_batch_items must be rejected (422) before reaching the
    # encoder — guards the memory-limited inference container against OOM.
    from ocellio_sidecar.settings import settings
    payload = {"texts": ["x"] * (settings.max_batch_items + 1)}
    assert client.post("/embed", json=payload).status_code == 422


def test_embed_rejects_oversized_item(client):
    from ocellio_sidecar.settings import settings
    payload = {"texts": ["x" * (settings.max_item_chars + 1)]}
    assert client.post("/embed", json=payload).status_code == 422


def test_rerank_rejects_oversized_passages(client):
    from ocellio_sidecar.settings import settings
    payload = {"query": "q",
               "passages": ["x"] * (settings.max_batch_items + 1)}
    assert client.post("/rerank", json=payload).status_code == 422
