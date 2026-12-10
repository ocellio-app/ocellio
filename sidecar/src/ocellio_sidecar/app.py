from fastapi import FastAPI
from pydantic import BaseModel, field_validator

from ocellio_sidecar.settings import settings

EMBED_MODEL = "bge-m3"
DIM = 1024


def _enforce_limits(items: list[str]) -> list[str]:
    """Bound request payloads so an oversized /embed or /rerank call can't OOM
    the memory-limited inference container. Raises ValueError (-> HTTP 422) when
    the item count or any single item's length exceeds the configured caps."""
    if len(items) > settings.max_batch_items:
        raise ValueError(
            f"too many items: {len(items)} > {settings.max_batch_items}")
    for i, s in enumerate(items):
        if len(s) > settings.max_item_chars:
            raise ValueError(
                f"item {i} exceeds {settings.max_item_chars} chars ({len(s)})")
    return items


class EmbedReq(BaseModel):
    texts: list[str]

    @field_validator("texts")
    @classmethod
    def _cap_texts(cls, v: list[str]) -> list[str]:
        return _enforce_limits(v)


class RerankReq(BaseModel):
    query: str
    passages: list[str]

    @field_validator("passages")
    @classmethod
    def _cap_passages(cls, v: list[str]) -> list[str]:
        return _enforce_limits(v)


def create_app(encoder) -> FastAPI:
    """Build the app around an Encoder. Production passes a BGEEncoder loaded
    at startup; tests pass a fake encoder."""
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"status": "ok",
                "models": ["bge-m3", "bge-reranker-v2-m3"], "warm": True}

    @app.post("/embed")
    def embed(req: EmbedReq):
        return {"model": EMBED_MODEL, "dim": DIM,
                "vectors": encoder.embed(req.texts)}

    @app.post("/rerank")
    def rerank(req: RerankReq):
        return {"scores": encoder.rerank(req.query, req.passages)}

    return app
