# src/ocellio/embed/worker.py
import asyncio
import json
import time
import asyncpg
import httpx
from ocellio.embed.hashing import content_hash
from ocellio.embed.client import Embedder
from ocellio.db.pool import make_pool
from ocellio.canon.canonical_key import canonical_key
from ocellio.curator.queue import enqueue as _curator_enqueue
from ocellio.settings import settings as _settings
from ocellio.auth.auth_events import prune as prune_auth_events

BATCH = 32  # default of settings.worker_batch (kept for readers)
PRUNE_EVERY_S = 24 * 3600


def _props(v) -> dict:
    return v if isinstance(v, dict) else json.loads(v)


def _embed_text(title: str, body: str | None, props: dict,
                max_chars: int | None = None) -> str:
    parts = [title]
    if body:
        parts.append(body)
    if props:
        parts.append(json.dumps(props, sort_keys=True, ensure_ascii=False))
    text = "\n".join(parts)
    # Cap the per-node payload so one huge node can't OOM the memory-limited
    # inference sidecar (prod-audit medium). Default from settings; overridable.
    limit = _settings.embed_max_chars if max_chars is None else max_chars
    return text[:limit] if len(text) > limit else text


async def run_once(pool: asyncpg.Pool, embedder: Embedder) -> int:
    """Embed every active, non-secret node whose content_hash is missing or stale.
    Returns how many were (re)embedded. Idempotent.

    Secret exclusion is failure-closed: kind is compared via canonical_key so
    that case/separator variants (Secret, SECRET, se-cret, 'secret ') are all
    caught — matching the write path's canonicalization, not the raw DB value."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT n.id, n.title, n.body, n.properties, n.kind, n.context, "
            "e.content_hash AS old, e.model AS oldmodel "
            "FROM nodes n LEFT JOIN embeddings e ON e.node_id = n.id "
            "WHERE n.status = 'active'")
        stale = []
        for r in rows:
            # failure-closed: skip any row whose kind canonicalizes to "secret"
            if r["kind"] is not None and canonical_key(r["kind"]) == "secret":
                continue
            h = content_hash(r["title"], r["body"], _props(r["properties"]))
            # Re-embed when content changed OR the embedding model changed
            # (e.g. STUB -> real bge-m3): the model check makes the swap
            # self-healing so stale stub vectors get replaced automatically.
            if r["old"] != h or r["oldmodel"] != embedder.model:
                stale.append((r["id"], _embed_text(r["title"], r["body"],
                                                   _props(r["properties"])), h,
                              r["context"]))
    if not stale:
        return 0

    now = time.monotonic()
    # Skip items that failed recently with the same content (retry later).
    stale = [x for x in stale
             if not (x[0] in _FAILED and _FAILED[x[0]][0] == x[2]
                     and _FAILED[x[0]][1] > now)]
    # Short texts first: the many small nodes are never stuck behind a long one.
    stale.sort(key=lambda x: len(x[1]))
    done = 0
    for chunk in _batches(stale, _settings.worker_batch, _settings.embed_batch_chars):
        done += await _embed_chunk(pool, embedder, chunk)
        print(f"[embed-worker] progress {done}/{len(stale)}", flush=True)
    return done


class SidecarUnavailable(Exception):
    """The sidecar cannot be reached at all (e.g. warming up after a deploy):
    abort the pass, park nothing, retry on the next tick (a65)."""


_UNREACHABLE = (httpx.ConnectError, httpx.ConnectTimeout)


# node_id -> (content_hash, monotonic time before which it is not retried)
_FAILED: dict = {}


def _batches(items: list, max_items: int, max_chars: int):
    """Group items by count AND total text length; an oversize item goes alone."""
    batch: list = []
    chars = 0
    for it in items:
        n = len(it[1])
        if batch and (len(batch) >= max_items or chars + n > max_chars):
            yield batch
            batch, chars = [], 0
        batch.append(it)
        chars += n
    if batch:
        yield batch


async def _embed_chunk(pool: asyncpg.Pool, embedder: Embedder, chunk: list) -> int:
    """Embed *chunk*; on failure split it so one bad or slow item cannot block
    the others (stall 2026-11-20). A single failing item is parked for
    worker_retry_after seconds and the pass moves on."""
    try:
        vectors = await embedder.embed([t for _, t, _, _ in chunk])
        if len(vectors) != len(chunk):
            raise ValueError(
                f"sidecar returned {len(vectors)} vectors for {len(chunk)} texts")
    except _UNREACHABLE as exc:
        # Not the items' fault: parking them would hold the whole backlog for
        # worker_retry_after after every sidecar restart (seen 2026-11-20).
        raise SidecarUnavailable(repr(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — isolate, never stop the pass
        if len(chunk) > 1:
            mid = len(chunk) // 2
            return (await _embed_chunk(pool, embedder, chunk[:mid])
                    + await _embed_chunk(pool, embedder, chunk[mid:]))
        nid, text, h, _ = chunk[0]
        _FAILED[nid] = (h, time.monotonic() + _settings.worker_retry_after)
        print(f"[embed-worker] node {nid} ({len(text)} chars) failed, retry later: "
              f"{exc!r}", flush=True)
        return 0
    done = 0
    async with pool.acquire() as conn:
        async with conn.transaction():
            for (nid, _, h, ctx), vec in zip(chunk, vectors):
                await conn.execute(
                    """INSERT INTO embeddings
                         (node_id, model, vector, content_hash, updated_at)
                       VALUES ($1, $2, $3::vector, $4, now())
                       ON CONFLICT (node_id) DO UPDATE
                         SET model=$2, vector=$3::vector, content_hash=$4,
                             updated_at=now()""",
                    nid, embedder.model, str(vec), h)
                # Embedding now exists → (re)trigger the curator for this node
                # so the embedding-based mechanics actually run (S3-B linking,
                # S3-A embedding near-dup pass). Atomic with the embedding.
                if _settings.curator_trigger_enabled:
                    await _curator_enqueue(conn, nid, ctx)
                _FAILED.pop(nid, None)
                done += 1
    return done


async def run_forever(pool: asyncpg.Pool, embedder: Embedder,
                      interval: float = 5.0) -> None:
    """Poll for stale nodes forever. Crash-safe: each pass is idempotent.
    Once a day it also applies the auth_events retention (G12)."""
    last_prune = 0.0
    while True:
        if last_prune == 0.0 or time.monotonic() - last_prune >= PRUNE_EVERY_S:
            last_prune = time.monotonic()
            try:
                async with pool.acquire() as conn:
                    n = await prune_auth_events(conn)
                if n:
                    print(f"[embed-worker] pruned {n} auth event(s) older than a year")
            except Exception as exc:  # retention must never stop embedding
                print(f"[embed-worker] auth_events prune failed: {exc!r}")
        try:
            n = await run_once(pool, embedder)
            if n:
                print(f"[embed-worker] embedded {n} node(s)", flush=True)
        except Exception as exc:  # never let one bad pass kill the loop
            print(f"[embed-worker] pass failed: {exc!r}", flush=True)
        await asyncio.sleep(interval)


def main() -> None:
    from ocellio.embed.client import make_embedder
    from ocellio.settings import settings

    async def _run():
        pool = await make_pool()
        embedder = make_embedder(settings, timeout=settings.worker_embed_timeout)
        try:
            await run_forever(pool, embedder,
                              interval=getattr(settings, "worker_interval", 5.0))
        finally:
            await pool.close()
            if hasattr(embedder, "aclose"):
                await embedder.aclose()
    asyncio.run(_run())


if __name__ == "__main__":
    main()
