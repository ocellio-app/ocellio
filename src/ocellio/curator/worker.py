"""Curator worker — drains the curator_queue outbox and runs the mechanics scoped
to each triggered node (event-driven; ADR ocellio:06a20285…).

Runs as its own container (like the embed worker). Crash-safe: each pass claims a
batch with FOR UPDATE SKIP LOCKED, processes best-effort, and marks processed even
on a per-row error (no poison-row loops). Governance stays conservative — proposals
queue as pending; nothing is auto-applied unless a threshold is configured.

Latency: the worker LISTENs on `NOTIFY_CHANNEL` and wakes within milliseconds of a
write (the enqueue fires the NOTIFY) — no poll delay. A slow fallback poll is kept
purely as a safety net for notifications missed while the worker was down, and the
listener is re-established on connection loss. This fulfils the ADR's "kein Polling".
"""
from __future__ import annotations

import asyncio

import asyncpg

from ocellio.curator.consolidation import run_consolidation_for_node
from ocellio.curator.governance import DEFAULT_GOVERNANCE, GovernanceConfig, from_settings
from ocellio.curator.linking import run_linking_for_node
from ocellio.curator.promotion import PROMOTION_MIN_COUNT, run_promotion_once
from ocellio.curator.proposals import expire_stale
from ocellio.curator.queue import NOTIFY_CHANNEL, claim_batch, mark_processed
from ocellio.curator.relation_namer import RelationNamer
from ocellio.curator.schema_evolution import ALIAS_SIM_THRESHOLD, run_schema_evolution_scan
from ocellio.curator.retrieval_feedback import RETRIEVAL_MIN_COUNT, run_retrieval_feedback_scan
from ocellio.db.pool import make_pool

# Small batch: the claim txn is held while each row is processed (scan + propose),
# so a small batch bounds how long the claimed rows stay locked.
BATCH = 5


async def run_once(pool: asyncpg.Pool, *, namer: RelationNamer | None = None,
                   config: GovernanceConfig = DEFAULT_GOVERNANCE, batch: int = BATCH) -> int:
    """Claim and process one batch of triggers. Returns how many were processed.
    `namer` (optional) is threaded only to the linking mechanic for LLM relation-naming."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            # When LLM naming is active, claim ONE node per txn so the (slow, per-call
            # bounded) naming work holds the claim transaction for at most one node's
            # worth of calls — not BATCH × that. The drain loop re-claims immediately.
            rows = await claim_batch(conn, 1 if namer is not None else batch)
            if not rows:
                return 0
            done: list[int] = []
            # Each mechanic runs best-effort AND in isolation: one failing must
            # neither stall the queue nor skip the other mechanic for that node.
            # The row is marked processed regardless (no poison-row loops); a missed
            # scan is recovered on the node's next write/embed re-trigger.
            for r in rows:
                nid, ctx = r["node_id"], r["context"]
                try:
                    await run_consolidation_for_node(pool, node_id=nid, context=ctx, config=config)
                except Exception as exc:  # noqa: BLE001
                    print(f"[curator-worker] consolidation failed for "
                          f"trigger {r['id']} ({nid}): {exc!r}")
                try:
                    # auto_threshold derived from the SAME config (single source of
                    # truth): present iff link auto-apply is configured, so sub-threshold
                    # link candidates are dropped rather than staged (ADR 2026-08-01).
                    await run_linking_for_node(
                        pool, node_id=nid, context=ctx, namer=namer, config=config,
                        auto_threshold=config.auto_apply_thresholds.get("link"))
                except Exception as exc:  # noqa: BLE001
                    print(f"[curator-worker] linking failed for "
                          f"trigger {r['id']} ({nid}): {exc!r}")
                done.append(r["id"])
            await mark_processed(conn, done)
            return len(done)


async def drain_all(pool: asyncpg.Pool, *, namer: RelationNamer | None = None,
                    config: GovernanceConfig = DEFAULT_GOVERNANCE, batch: int = BATCH) -> int:
    """Drain the whole outbox: run batches until one comes back empty. A single
    NOTIFY may cover several enqueues (or a backlog from downtime), so one wake
    must clear everything pending, not just one batch."""
    total = 0
    while True:
        n = await run_once(pool, namer=namer, config=config, batch=batch)
        total += n
        if n == 0:
            return total


async def run_forever(pool: asyncpg.Pool, *, listen_dsn: str, fallback_interval: float = 30.0,
                      namer: RelationNamer | None = None,
                      config: GovernanceConfig = DEFAULT_GOVERNANCE) -> None:
    """Event-driven drain. Wakes on a Postgres NOTIFY (sub-second latency); the
    `fallback_interval` poll is only a safety net for notifications missed while the
    worker was down. The LISTEN runs on a DEDICATED standalone connection (not a pool
    slot) so it can be held open for the worker's lifetime without ever starving the
    drain path — even if the pool is sized to 1. Crash-safe: a FRESH connection is
    established on every (re)connect (asyncpg has no remove_termination_listener, so a
    fresh-then-close()d connection is how we avoid accumulating listeners), and the
    fallback tick guarantees liveness even if NOTIFY delivery breaks entirely."""
    wake = asyncio.Event()
    wake.set()  # drain once on startup — catch anything enqueued while we were down

    def _on_event(*_a) -> None:        # NOTIFY callback (conn, pid, channel, payload)
        wake.set()

    def _on_terminate(_conn) -> None:  # connection died — wake to re-establish
        wake.set()

    while True:  # outer loop: (re)establish a fresh dedicated LISTEN connection
        try:
            listen_conn = await asyncpg.connect(listen_dsn)
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] cannot connect listener: {exc!r}")
            await asyncio.sleep(min(fallback_interval, 5.0))
            continue
        listen_conn.add_termination_listener(_on_terminate)
        try:
            await listen_conn.add_listener(NOTIFY_CHANNEL, _on_event)
            while True:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=fallback_interval)
                except asyncio.TimeoutError:
                    pass  # fallback tick — drain even without a NOTIFY
                wake.clear()
                if listen_conn.is_closed():
                    break  # outer loop establishes a fresh listener
                try:
                    n = await drain_all(pool, namer=namer, config=config)
                    if n:
                        print(f"[curator-worker] processed {n} trigger(s)")
                except Exception as exc:  # never let one bad drain kill the loop
                    print(f"[curator-worker] drain failed: {exc!r}")
        except Exception as exc:  # noqa: BLE001 — listener setup/teardown hiccup
            print(f"[curator-worker] listener loop failed, re-establishing: {exc!r}")
            await asyncio.sleep(1.0)
        finally:
            try:
                await listen_conn.close()  # drops the listener with the connection
            except Exception:  # noqa: BLE001
                pass


async def run_schema_forever(pool: asyncpg.Pool, *, interval: float = 3600.0,
                             sim_threshold: float = ALIAS_SIM_THRESHOLD,
                             config: GovernanceConfig = DEFAULT_GOVERNANCE) -> None:
    """Periodic global schema-evolution scan (S3-C). Not node-scoped, so it runs on its
    own cadence ALONGSIDE the outbox drain — no NOTIFY, no claim txn (read-only scan;
    each proposal is its own short txn). Best-effort: one bad pass never kills the loop.
    Scans on start, then every `interval`."""
    while True:
        try:
            props = await run_schema_evolution_scan(pool, sim_threshold=sim_threshold, config=config)
            if props:
                print(f"[curator-worker] schema-evolution: {len(props)} alias proposal(s)")
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] schema-evolution pass failed: {exc!r}")
        await asyncio.sleep(interval)


async def run_retrieval_feedback_forever(pool: asyncpg.Pool, *, interval: float = 3600.0,
                                         min_count: int = RETRIEVAL_MIN_COUNT,
                                         config: GovernanceConfig = DEFAULT_GOVERNANCE) -> None:
    """Periodic global retrieval-feedback scan (S3-D). Like schema-evolution: not
    node-scoped, own cadence, no NOTIFY/claim txn, best-effort. Reads the co_retrieval
    signal and proposes weak links for co-retrieved-but-unlinked pairs. Scans on start,
    then every `interval`."""
    while True:
        try:
            props = await run_retrieval_feedback_scan(pool, min_count=min_count, config=config)
            if props:
                print(f"[curator-worker] retrieval-feedback: {len(props)} link proposal(s)")
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] retrieval-feedback pass failed: {exc!r}")
        await asyncio.sleep(interval)


async def run_promotion_forever(pool: asyncpg.Pool, *, interval: float = 3600.0,
                                min_count: int = PROMOTION_MIN_COUNT,
                                config: GovernanceConfig = DEFAULT_GOVERNANCE) -> None:
    """Periodic global promotion scan (S3 registry governance). Like the other
    global scans: not node-scoped, own cadence, no NOTIFY/claim txn, best-effort.
    Proposes promoting well-observed emerging kinds/relations to 'established'
    (pending/admin-confirmed). Scans on start, then every `interval`."""
    while True:
        try:
            props = await run_promotion_once(pool, min_count=min_count, config=config)
            if props:
                print(f"[curator-worker] promotion: {len(props)} promote proposal(s)")
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] promotion pass failed: {exc!r}")
        await asyncio.sleep(interval)


async def run_expiry_forever(pool: asyncpg.Pool, *, interval: float = 3600.0,
                             ttl_days: int = 30) -> None:
    """Periodic proposal-TTL expiry (S5-P2 ADR 2026-08-01, Entscheidung 3). Like the
    other global scans: not node-scoped, own cadence, no NOTIFY/claim txn, best-effort.
    `ttl_days <= 0` is the off-switch — the pass is skipped (the loop keeps ticking,
    so re-enabling via settings only needs a worker restart, same as the other flags,
    not a code change). Runs on start, then every `interval`."""
    while True:
        try:
            if ttl_days > 0:
                n = await expire_stale(pool, ttl_days=ttl_days)
                if n:
                    print(f"[curator-worker] proposal-expiry: {n} proposal(s) expired")
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] proposal-expiry pass failed: {exc!r}")
        await asyncio.sleep(interval)


async def run_auth_events_retention_forever(pool: asyncpg.Pool, *, days: int,
                                            interval: float = 86400.0) -> None:
    """Daily auth_events retention (task 06aca2a7, owner 2026-11-28 "180 days").
    Best-effort like the other global passes; `days <= 0` keeps everything.
    Runs on start, then every `interval`."""
    from ocellio.auth.retention import purge_old_auth_events
    while True:
        try:
            n = await purge_old_auth_events(pool, days=days)
            if n:
                print(f"[curator-worker] auth-events retention: {n} row(s) older than "
                      f"{days}d deleted")
        except Exception as exc:  # noqa: BLE001
            print(f"[curator-worker] auth-events retention pass failed: {exc!r}")
        await asyncio.sleep(interval)


async def relation_alias_pass(pool: asyncpg.Pool, mode: str) -> None:
    """FR-5 (task 06b088cb-dd81): report the edges under old relation names
    at start; rewrite them only with mode "apply" (the owner's go)."""
    from ocellio.ops import relation_aliases
    try:
        found = await relation_aliases.report(pool)
        if not found:
            print("[curator-worker] relation aliases: no edges under old names")
            return
        for old, info in found.items():
            print(f"[curator-worker] relation aliases ({mode}): {old} -> {info['canonical']}"
                  f"{' (reversed)' if info['reversed'] else ''}: {info['edges']} edge(s)")
        if mode == "apply":
            n = await relation_aliases.apply(pool)
            print(f"[curator-worker] relation aliases: {n} edge(s) rewritten")
    except Exception as exc:  # noqa: BLE001
        print(f"[curator-worker] relation aliases pass failed: {exc!r}")


def _periodic_tasks(pool: asyncpg.Pool, settings,
                    config: GovernanceConfig = DEFAULT_GOVERNANCE) -> list:
    """The global periodic scan loops the settings flags enable. Separate from
    main() so the flag gating is unit-testable. Promotion and proposal-expiry are
    ON by default — both mechanical, no external deps (see settings.py); expiry's
    own off-switch is `ttl_days <= 0`, so it is always wired in here rather than
    gated by a separate enabled-flag.

    `config` (from_settings) is threaded into EVERY governance-aware loop (Plan T1:
    all production entrypoints pass config, not DEFAULT_GOVERNANCE). run_expiry_forever
    is the sole exception — it only ages out pending rows and has no governance."""
    tasks: list = []
    if getattr(settings, "curator_schema_evolution_enabled", False):
        print("[curator-worker] schema-evolution ENABLED")
        tasks.append(run_schema_forever(
            pool, interval=getattr(settings, "curator_schema_interval", 3600.0),
            sim_threshold=getattr(settings, "curator_alias_sim_threshold", ALIAS_SIM_THRESHOLD),
            config=config))
    if getattr(settings, "curator_retrieval_feedback_enabled", False):
        print("[curator-worker] retrieval-feedback ENABLED")
        tasks.append(run_retrieval_feedback_forever(
            pool, interval=getattr(settings, "curator_retrieval_interval", 3600.0),
            min_count=getattr(settings, "curator_retrieval_min_count", RETRIEVAL_MIN_COUNT),
            config=config))
    if getattr(settings, "curator_promotion_enabled", True):
        print("[curator-worker] promotion ENABLED")
        tasks.append(run_promotion_forever(
            pool, interval=getattr(settings, "curator_promotion_interval", 3600.0),
            min_count=getattr(settings, "curator_promotion_min_count", PROMOTION_MIN_COUNT),
            config=config))
    ttl_days = getattr(settings, "curator_proposal_ttl_days", 30)
    print(f"[curator-worker] proposal-expiry {'ENABLED' if ttl_days > 0 else 'disabled'} "
          f"(ttl={ttl_days}d)")
    tasks.append(run_expiry_forever(pool, ttl_days=ttl_days))
    keep = getattr(settings, "auth_events_retention_days", 180)
    print(f"[curator-worker] auth-events retention "
          f"{f'{keep}d' if keep > 0 else 'off (kept forever)'}")
    tasks.append(run_auth_events_retention_forever(pool, days=keep))
    return tasks


def main() -> None:
    from ocellio.curator.relation_namer import make_relation_namer
    from ocellio.settings import settings

    async def _run():
        pool = await make_pool()
        namer = make_relation_namer(settings)
        if namer is None and getattr(settings, "llm_relation_naming_enabled", False):
            print("[curator-worker] WARNING: LLM relation-naming is ENABLED but "
                  "OCELLIO_LLM_API_KEY is empty — staying mechanical ('mentions')")
        else:
            print(f"[curator-worker] LLM relation-naming {'ENABLED' if namer else 'disabled'}")
        # Build governance ONCE from settings and thread it down the whole drain
        # path (run_forever → drain_all → run_once → mechanics). Without this the
        # worker ran on DEFAULT_GOVERNANCE and never auto-applied anything.
        config = from_settings(settings)
        link_thr = config.auto_apply_thresholds.get("link")
        link_state = f"ENABLED @ {link_thr:.2f}" if link_thr is not None else "disabled"
        print(f"[curator-worker] link auto-apply {link_state}")
        tasks = [run_forever(
            pool, listen_dsn=settings.database_url, namer=namer, config=config,
            fallback_interval=getattr(settings, "curator_worker_fallback_interval", 30.0))]
        tasks += _periodic_tasks(pool, settings, config)
        await relation_alias_pass(pool, getattr(settings, "relation_alias_cleanup", "report"))
        try:
            await asyncio.gather(*tasks)
        finally:
            await pool.close()
            if namer is not None and hasattr(namer, "aclose"):
                await namer.aclose()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
