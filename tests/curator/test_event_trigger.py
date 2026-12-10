import asyncio

from ocellio.core.nodes import create_node, update_node
from ocellio.curator import proposals as P
from ocellio.curator import queue as Q
from ocellio.curator import worker as W
from ocellio.curator.consolidation import scan_candidates_for_node
from ocellio.domain.events import CreateNode, UpdateNode


async def _n(pool, title, kind=None):
    return await create_node(pool, CreateNode(title=title, kind=kind, context="dev"), actor="t")


async def _pending_for(pool, node_id):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM curator_queue WHERE node_id=$1 AND processed_at IS NULL",
            node_id)


# --------------------------------------------------------------------------- #
# write-path outbox enqueue
# --------------------------------------------------------------------------- #
async def test_create_node_enqueues_trigger(pool):
    n = await _n(pool, "Trigger probe alpha")
    assert await _pending_for(pool, n["id"]) == 1


async def test_update_node_enqueue_is_deduped(pool):
    n = await _n(pool, "Trigger probe beta")           # create → 1 pending
    await update_node(pool, UpdateNode(id=n["id"], expected_version=1, body="x"), actor="t")
    assert await _pending_for(pool, n["id"]) == 1       # ON CONFLICT → still 1 pending


# --------------------------------------------------------------------------- #
# queue repo
# --------------------------------------------------------------------------- #
async def test_queue_claim_and_mark_processed(pool):
    await _n(pool, "Queue probe")
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await Q.claim_batch(conn, 10)
            assert len(rows) >= 1
            await Q.mark_processed(conn, [r["id"] for r in rows])
    async with pool.acquire() as conn:
        assert await Q.pending_count(conn) == 0


# --------------------------------------------------------------------------- #
# node-scoped scan
# --------------------------------------------------------------------------- #
async def test_scan_for_node_finds_near_dup_older_is_into(pool):
    a = await _n(pool, "Quarterly report Q3")
    b = await _n(pool, "Quarterly report Q3 (copy)")
    cands = await scan_candidates_for_node(pool, node_id=b["id"], title_threshold=0.5)
    assert len(cands) == 1
    assert {cands[0].into_id, cands[0].from_id} == {str(a["id"]), str(b["id"])}
    assert cands[0].into_id == str(a["id"])  # older (smaller uuid7) is the merge target


async def test_scan_for_node_excludes_secret(pool):
    await _n(pool, "Secret near dup", kind="secret")
    b = await _n(pool, "Secret near dup (copy)", kind="secret")
    cands = await scan_candidates_for_node(pool, node_id=b["id"], title_threshold=0.5)
    assert cands == []


async def test_scan_for_node_distinct_returns_none(pool):
    await _n(pool, "Postgres connection pooling")
    b = await _n(pool, "Banana bread recipe")
    cands = await scan_candidates_for_node(pool, node_id=b["id"], title_threshold=0.5)
    assert cands == []


# --------------------------------------------------------------------------- #
# worker end-to-end: triggers (auto-enqueued by the writes) → proposal
# --------------------------------------------------------------------------- #
async def test_worker_drains_triggers_into_merge_proposal(pool):
    await _n(pool, "Onboarding checklist final")
    await _n(pool, "Onboarding checklist final (copy)")  # near-dup → both writes enqueued
    processed = await W.run_once(pool)
    assert processed >= 2
    assert await P.count_proposals(pool, status="pending") >= 1   # near-dup proposed
    async with pool.acquire() as conn:
        assert await Q.pending_count(conn) == 0                   # queue drained


async def test_drain_all_empties_queue_in_one_wake(pool):
    # Several enqueues, one drain_all → queue fully cleared (a single NOTIFY must
    # clear the whole backlog, not just one BATCH).
    for i in range(7):
        await _n(pool, f"Drain backlog node {i}")
    processed = await W.drain_all(pool)
    assert processed >= 7
    async with pool.acquire() as conn:
        assert await Q.pending_count(conn) == 0


# --------------------------------------------------------------------------- #
# NOTIFY wake signal — the write fires it cross-connection (event-driven)
# --------------------------------------------------------------------------- #
async def test_enqueue_fires_notify(pool):
    got = asyncio.Event()

    def _cb(*_a):
        got.set()

    listen = await pool.acquire()
    await listen.add_listener(Q.NOTIFY_CHANNEL, _cb)
    try:
        await _n(pool, "Notify wake probe")   # create_node → enqueue → NOTIFY
        await asyncio.wait_for(got.wait(), timeout=5)   # raises on no-notify
    finally:
        await listen.remove_listener(Q.NOTIFY_CHANNEL, _cb)
        await pool.release(listen)


async def test_run_forever_drains_via_notify_not_poll(pool, pg_dsn):
    # The real production loop: a long fallback (60s) means any drain inside the
    # timeout MUST have come from the NOTIFY wake, not the safety-net poll.
    task = asyncio.create_task(
        W.run_forever(pool, listen_dsn=pg_dsn, fallback_interval=60.0))
    try:
        await _n(pool, "Live notify probe final")
        await _n(pool, "Live notify probe final (copy)")  # near-dup

        # Wait for the condition we actually assert, not a proxy for it. A visible
        # proposal does NOT imply a drained queue: drain_all loops run_once until a
        # batch comes back empty, and EACH run_once commits its own transaction. The
        # batch holding the first node can therefore commit its merge proposal while
        # the second node's trigger is still unprocessed — a poll that stops at the
        # proposal sees that intermediate state and the queue assertion fails. Under
        # load this hit ~4 in 120 runs (2026-09-14); the timing was never the issue.
        async def _await_drained():
            while True:
                if await P.count_proposals(pool, status="pending") >= 1:
                    async with pool.acquire() as conn:
                        if await Q.pending_count(conn) == 0:
                            return
                await asyncio.sleep(0.05)

        await asyncio.wait_for(_await_drained(), timeout=10)    # NOTIFY-driven
        async with pool.acquire() as conn:
            assert await Q.pending_count(conn) == 0             # queue drained
        assert await P.count_proposals(pool, status="pending") >= 1
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
