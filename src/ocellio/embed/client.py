# src/ocellio/embed/client.py
import hashlib
from typing import Protocol, runtime_checkable


@runtime_checkable
class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
    @property
    def model(self) -> str: ...
    @property
    def dim(self) -> int: ...


class StubEmbedder:
    """Deterministic, dependency-free embedder for tests. Maps each text to a
    fixed-dim vector derived from its sha256 — same text → same vector."""
    def __init__(self, dim: int = 1024) -> None:
        self._dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            h = hashlib.sha256(t.encode("utf-8")).digest()
            vec = [((h[i % len(h)] / 255.0) * 2 - 1) for i in range(self._dim)]
            out.append(vec)
        return out

    @property
    def model(self) -> str:
        return "stub"

    @property
    def dim(self) -> int:
        return self._dim


import httpx


def make_embedder(settings, *, timeout: float = 30.0) -> "StubEmbedder | HttpEmbedder":
    """
    Factory: returns a StubEmbedder when ``settings.stub_sidecar`` is True,
    or an HttpEmbedder backed by ``settings.sidecar_url`` otherwise.

    Called once during app lifespan startup; the result is stored on
    ``app.state.embedder`` for retrieval by MCP tool handlers.
    """
    if settings.stub_sidecar:
        return StubEmbedder()
    return HttpEmbedder(settings.sidecar_url, timeout=timeout)


class HttpEmbedder:
    """Embedder backed by the inference sidecar's /embed endpoint."""
    def __init__(self, base_url: str, *, model: str = "bge-m3", dim: int = 1024,
                 timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._model = model
        self._dim = dim
        self._client = httpx.AsyncClient(
            base_url=self._base, timeout=timeout, transport=transport)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        resp = await self._client.post("/embed", json={"texts": texts})
        resp.raise_for_status()
        return resp.json()["vectors"]

    @property
    def model(self) -> str:
        return self._model

    @property
    def dim(self) -> int:
        return self._dim

    async def aclose(self) -> None:
        await self._client.aclose()
