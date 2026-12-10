from pydantic_settings import BaseSettings, SettingsConfigDict


def resolve_device(requested: str, has_cuda: bool, has_mps: bool) -> str:
    """Pure device resolution. 'auto' picks cuda > mps > cpu; an explicit
    device is returned unchanged. Unit-testable without importing torch."""
    if requested and requested != "auto":
        return requested
    if has_cuda:
        return "cuda"
    if has_mps:
        return "mps"
    return "cpu"


class SidecarSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OCELLIO_SIDECAR_")

    embed_model: str = "BAAI/bge-m3"
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    device: str = "auto"        # auto | cpu | cuda | mps
    host: str = "0.0.0.0"
    port: int = 8000
    # Embed-only mode: when false, the reranker model is NOT loaded (halves the
    # CPU-host RAM footprint). Retrieval falls back to RRF order when /rerank is
    # unavailable, so disabling the reranker degrades gracefully.
    enable_rerank: bool = True
    # Request payload caps for /embed and /rerank. Bound the batch size and the
    # per-item character length so an oversized request can't OOM the
    # memory-limited inference container; violations return 422 (prod-audit medium).
    max_batch_items: int = 64
    max_item_chars: int = 100_000


settings = SidecarSettings()
