from typing import Protocol
from ocellio_sidecar.settings import settings, resolve_device


class Encoder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def rerank(self, query: str, passages: list[str]) -> list[float]: ...


class BGEEncoder:
    """Real encoder — loads BGE-M3 (dense), and BGE-reranker only when
    enable_rerank is true. Embed-only (enable_rerank=false) halves the CPU-host
    RAM footprint; rerank() then returns [] and the retrieval path falls back to
    RRF order (fail-open). Not imported in tests (would pull torch + weights)."""
    def __init__(self, embed_model: str | None = None,
                 rerank_model: str | None = None,
                 device: str | None = None,
                 enable_rerank: bool | None = None) -> None:
        import torch
        from FlagEmbedding import BGEM3FlagModel
        dev = resolve_device(device or settings.device,
                             torch.cuda.is_available(),
                             torch.backends.mps.is_available())
        use_fp16 = dev == "cuda"
        self._embed = BGEM3FlagModel(embed_model or settings.embed_model,
                                     use_fp16=use_fp16, devices=dev)
        want_rerank = settings.enable_rerank if enable_rerank is None else enable_rerank
        if want_rerank:
            from FlagEmbedding import FlagReranker
            self._rerank = FlagReranker(rerank_model or settings.rerank_model,
                                        use_fp16=use_fp16, devices=dev)
        else:
            self._rerank = None  # embed-only: reranker not loaded

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = self._embed.encode(texts, return_dense=True)["dense_vecs"]
        return [list(map(float, v)) for v in out]

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        if not passages or self._rerank is None:
            return []  # embed-only → empty scores → caller falls back to RRF
        scores = self._rerank.compute_score([[query, p] for p in passages])
        return [float(s) for s in (scores if isinstance(scores, list) else [scores])]
