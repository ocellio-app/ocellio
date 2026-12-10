# tests/test_embed_worker.py
from ocellio.core.nodes import create_node, update_node
from ocellio.domain.events import CreateNode, UpdateNode
from ocellio.embed.client import StubEmbedder
from ocellio.embed.worker import run_once


async def _count_embeddings(pool):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM embeddings")


async def test_run_once_embeds_active_nodes(pool):
    await create_node(pool, CreateNode(title="A", body="hello", context="dev"),
                      actor="t")
    n = await run_once(pool, StubEmbedder(dim=1024))
    assert n == 1
    assert await _count_embeddings(pool) == 1


async def test_run_once_is_idempotent(pool):
    await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await run_once(pool, StubEmbedder(dim=1024))
    second = await run_once(pool, StubEmbedder(dim=1024))   # nothing stale
    assert second == 0


async def test_changed_node_is_reembedded(pool):
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await run_once(pool, StubEmbedder(dim=1024))
    async with pool.acquire() as conn:
        h1 = await conn.fetchval(
            "SELECT content_hash FROM embeddings WHERE node_id=$1", a["id"])
    await update_node(pool, UpdateNode(id=a["id"], expected_version=1,
                                       title="A-renamed"), actor="t")
    changed = await run_once(pool, StubEmbedder(dim=1024))
    assert changed == 1
    async with pool.acquire() as conn:
        h2 = await conn.fetchval(
            "SELECT content_hash FROM embeddings WHERE node_id=$1", a["id"])
    assert h1 != h2


async def test_archived_nodes_are_skipped(pool):
    from ocellio.core.nodes import archive_node
    a = await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await archive_node(pool, a["id"], expected_version=1, actor="t")
    n = await run_once(pool, StubEmbedder(dim=1024))
    assert n == 0


async def test_secret_nodes_are_not_embedded(pool):
    """Nodes with kind='secret' must never become semantically searchable."""
    await create_node(pool, CreateNode(title="API Key", body="supersecret",
                                       context="dev", kind="secret"), actor="t")
    n = await run_once(pool, StubEmbedder(dim=1024))
    assert n == 0
    assert await _count_embeddings(pool) == 0


import pytest


@pytest.mark.parametrize("secret_kind", ["secret", "Secret", "SECRET", "se-cret", "secret "])
async def test_secret_variants_are_not_embedded(pool, secret_kind):
    await create_node(pool, CreateNode(title="leak", body="topsecret",
                                       kind=secret_kind, context="dev"), actor="t")
    n = await run_once(pool, StubEmbedder(dim=1024))
    assert n == 0
    assert await _count_embeddings(pool) == 0


async def test_property_only_change_reembeds_with_properties_in_text(pool):
    class RecordingStub(StubEmbedder):
        def __init__(self, dim=1024):
            super().__init__(dim=dim)
            self.seen: list[str] = []
        async def embed(self, texts):
            self.seen.extend(texts)
            return await super().embed(texts)

    a = await create_node(pool, CreateNode(title="A", context="dev",
                                           properties={"k": "v1"}), actor="t")
    await run_once(pool, RecordingStub())
    # change ONLY properties
    await update_node(pool, UpdateNode(id=a["id"], expected_version=1,
                                       properties={"k": "v2-distinct"}), actor="t")
    rec = RecordingStub()
    changed = await run_once(pool, rec)
    assert changed == 1
    assert any("v2-distinct" in t for t in rec.seen)  # properties reach the embedder


async def test_model_change_triggers_reembed(pool):
    """Swapping the embedding model (e.g. STUB -> bge-m3) re-embeds unchanged
    nodes so stale vectors from the old model are replaced (self-healing)."""
    class BgeishStub(StubEmbedder):
        @property
        def model(self) -> str:
            return "bge-m3"

    await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    first = await run_once(pool, StubEmbedder(dim=1024))   # model='stub'
    assert first == 1
    # Same content, different model -> must re-embed.
    changed = await run_once(pool, BgeishStub(dim=1024))
    assert changed == 1
    async with pool.acquire() as conn:
        model = await conn.fetchval("SELECT model FROM embeddings")
    assert model == "bge-m3"
    # Idempotent once the model matches.
    again = await run_once(pool, BgeishStub(dim=1024))
    assert again == 0


async def test_embed_count_mismatch_writes_nothing(pool):
    """A short answer from the sidecar never pairs vectors with the wrong
    nodes. Since the stall fix (task 06b009fd) it no longer aborts the pass:
    nothing is written, the nodes are parked and retried later."""
    from ocellio.embed import worker as W

    class ShortStub(StubEmbedder):
        async def embed(self, texts):
            return (await super().embed(texts))[:-1]  # drop one
    W._FAILED.clear()
    await create_node(pool, CreateNode(title="A", context="dev"), actor="t")
    await create_node(pool, CreateNode(title="B", context="dev"), actor="t")
    assert await run_once(pool, ShortStub()) == 0
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM embeddings") == 0
    assert len(W._FAILED) == 2
    W._FAILED.clear()


def test_embed_text_truncates_to_explicit_max():
    from ocellio.embed.worker import _embed_text
    out = _embed_text("title", "x" * 500_000, {}, max_chars=1000)
    assert len(out) == 1000


def test_embed_text_truncates_to_settings_default():
    from ocellio.embed.worker import _embed_text
    from ocellio.settings import settings
    out = _embed_text("t", "x" * (settings.embed_max_chars + 5000), {})
    assert len(out) == settings.embed_max_chars
