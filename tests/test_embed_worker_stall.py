"""Stall fix 2026-11-20 (task 06b009fd): one slow or failing text must not
block the embedding of every other node; batches are bounded by characters."""
import pytest

from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.embed import worker as W
from ocellio.embed.client import HttpEmbedder, StubEmbedder, make_embedder


class PoisonEmbedder(StubEmbedder):
    """Fails every batch that contains the poison marker (like a sidecar
    timeout on a too-long text) and records batch sizes."""

    def __init__(self):
        super().__init__(dim=1024)
        self.batches: list[int] = []
        self.chars: list[int] = []

    async def embed(self, texts):
        self.batches.append(len(texts))
        self.chars.append(sum(len(t) for t in texts))
        if any("POISON" in t for t in texts):
            raise TimeoutError("ReadTimeout")
        return await super().embed(texts)


@pytest.fixture(autouse=True)
def _clear_failed():
    W._FAILED.clear()
    yield
    W._FAILED.clear()


async def _node(pool, title, body=None):
    return await create_node(pool, CreateNode(title=title, body=body, context="dev"),
                             actor="t")


async def _embedded(pool) -> set[str]:
    async with pool.acquire() as conn:
        return {str(r["node_id"]) for r in await conn.fetch("SELECT node_id FROM embeddings")}


async def test_one_failing_node_does_not_block_the_rest(pool):
    good = [str((await _node(pool, f"good node {i}"))["id"]) for i in range(5)]
    bad = str((await _node(pool, "POISON node"))["id"])
    emb = PoisonEmbedder()
    done = await W.run_once(pool, emb)
    have = await _embedded(pool)
    assert done == 5 and set(good) <= have and bad not in have
    assert bad in {str(k) for k in W._FAILED}
    # next pass: the parked node is skipped, nothing is re-sent
    emb.batches.clear()
    assert await W.run_once(pool, emb) == 0 and emb.batches == []


async def test_parked_node_is_retried_after_change(pool):
    from ocellio.core.nodes import update_node
    from ocellio.domain.events import UpdateNode
    n = await _node(pool, "POISON at first")
    emb = PoisonEmbedder()
    await W.run_once(pool, emb)
    assert str(n["id"]) not in await _embedded(pool)
    await update_node(pool, UpdateNode(id=n["id"], title="clean now", expected_version=1),
                      actor="t")
    assert await W.run_once(pool, emb) == 1


async def test_batches_bounded_by_characters(pool, monkeypatch):
    monkeypatch.setattr(W._settings, "embed_batch_chars", 2_000)
    for i in range(6):
        await _node(pool, f"long {i}", body="x" * 900)
    emb = PoisonEmbedder()
    assert await W.run_once(pool, emb) == 6
    assert max(emb.chars) <= 2_000 or max(emb.batches) == 1
    assert len(emb.batches) >= 3


def test_batches_helper_puts_oversize_item_alone():
    items = [("a", "x" * 10, "h", "c"), ("b", "x" * 500, "h", "c"), ("c", "x" * 10, "h", "c")]
    assert [len(b) for b in W._batches(items, 32, 100)] == [1, 1, 1]
    assert [len(b) for b in W._batches(items[:1] * 5, 2, 1_000)] == [2, 2, 1]


def test_worker_embedder_gets_long_timeout():
    class S:
        stub_sidecar = False
        sidecar_url = "http://sidecar:8000"
    emb = make_embedder(S(), timeout=300.0)
    assert isinstance(emb, HttpEmbedder) and emb._client.timeout.read == 300.0
    assert make_embedder(S())._client.timeout.read == 30.0


async def test_unreachable_sidecar_parks_nothing(pool):
    """a65: a sidecar that is down (deploy warm-up) aborts the pass without
    parking — the next tick embeds everything once it is back."""
    import httpx

    class DownEmbedder(StubEmbedder):
        down = True

        async def embed(self, texts):
            if self.down:
                raise httpx.ConnectError("All connection attempts failed")
            return await super().embed(texts)

    for i in range(4):
        await _node(pool, f"node {i}")
    emb = DownEmbedder()
    with pytest.raises(W.SidecarUnavailable):
        await W.run_once(pool, emb)
    assert W._FAILED == {}
    emb.down = False
    assert await W.run_once(pool, emb) == 4
