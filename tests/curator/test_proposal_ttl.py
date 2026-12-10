"""S5-P2 Task 3: proposal TTL (ADR 2026-08-01, decision 3 — "An inbox that only
grows is not an inbox"). `proposals.expire_stale` flips PENDING proposals older than
`ttl_days` to status='expired' (decided_by 'curator:expiry'); already-decided proposals
are never touched, no matter how old. The periodic wrapper `worker.run_expiry_forever`
adds the actual off-switch: `ttl_days <= 0` skips the expiry pass entirely (the raw SQL
itself has no ttl_days==0 special case — `make_interval(days => 0)` would match every
past created_at, so the no-op MUST live in the loop, not the helper)."""
import asyncio

from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.curator import worker as W
from ocellio.domain.events import CreateNode


async def _n(pool, title):
    return await create_node(pool, CreateNode(title=title, context="dev"), actor="t")


async def _backdated_proposal(pool, *, age_days: float, status: str = "pending"):
    """A proposal whose created_at sits `age_days` in the past. Created via the normal
    create_proposal path (so it goes through the real insert/dedupe machinery), then
    backdated with a direct UPDATE — a raw INSERT would bypass that machinery."""
    a = await _n(pool, "Alpha")
    b = await _n(pool, "Alpha (dup)")
    p = await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.9, proposed_by="consolidation", target_refs=[a["id"], b["id"]],
        context="dev")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE proposals SET created_at = now() - make_interval(days => $1) "
            "WHERE id = $2", age_days, p["id"])
    if status != "pending":
        # set_decided only touches status/decided_at/decided_by — created_at (already
        # backdated above) is left alone.
        await P.set_decided(pool, p["id"], status, "admin")
    return p["id"]


async def _backdated_pending_by(pool, *, days: int, hours: int):
    """A pending proposal backdated by an exact days+hours interval (make_interval's
    `days`/`hours` are integers — a fractional day would not encode), for pinning the
    TTL boundary. Same real create_proposal path as _backdated_proposal, then UPDATE."""
    a = await _n(pool, "Alpha")
    b = await _n(pool, "Alpha (dup)")
    p = await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.9, proposed_by="consolidation", target_refs=[a["id"], b["id"]],
        context="dev")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE proposals SET created_at = now() - make_interval(days => $1, hours => $2) "
            "WHERE id = $3", days, hours, p["id"])
    return p["id"]


async def test_expire_stale_boundary_just_over_ttl_expires(pool):
    # exactly 30d + 1h old → strictly older than the 30d TTL → expired.
    pid = await _backdated_pending_by(pool, days=30, hours=1)
    assert await P.expire_stale(pool, ttl_days=30) == 1
    assert (await P.get_proposal(pool, pid))["status"] == "expired"


async def test_expire_stale_boundary_just_under_ttl_survives(pool):
    # 29d 23h old → within the 30d TTL → left pending.
    pid = await _backdated_pending_by(pool, days=29, hours=23)
    assert await P.expire_stale(pool, ttl_days=30) == 0
    assert (await P.get_proposal(pool, pid))["status"] == "pending"


async def test_expire_stale_expires_pending_older_than_ttl(pool):
    pid = await _backdated_proposal(pool, age_days=40)
    n = await P.expire_stale(pool, ttl_days=30)
    assert n == 1
    row = await P.get_proposal(pool, pid)
    assert row["status"] == "expired"
    assert row["decided_by"] == "curator:expiry"
    assert row["decided_at"] is not None


async def test_expire_stale_leaves_recent_pending_untouched(pool):
    pid = await _backdated_proposal(pool, age_days=5)
    n = await P.expire_stale(pool, ttl_days=30)
    assert n == 0
    row = await P.get_proposal(pool, pid)
    assert row["status"] == "pending"
    assert row["decided_by"] is None


async def test_expire_stale_leaves_decided_status_untouched(pool):
    pid = await _backdated_proposal(pool, age_days=90, status="approved")
    n = await P.expire_stale(pool, ttl_days=30)
    assert n == 0
    row = await P.get_proposal(pool, pid)
    assert row["status"] == "approved"
    assert row["decided_by"] == "admin"  # untouched by expiry, not overwritten


async def test_run_expiry_forever_ttl_zero_is_noop(pool):
    # A very old pending proposal that WOULD be expired at any positive ttl. With
    # ttl_days=0 the loop must never call expire_stale — verified by letting the loop
    # tick a few times (short interval) and confirming nothing changed.
    pid = await _backdated_proposal(pool, age_days=9999)
    task = asyncio.create_task(
        W.run_expiry_forever(pool, interval=0.02, ttl_days=0))
    await asyncio.sleep(0.08)  # several ticks
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    row = await P.get_proposal(pool, pid)
    assert row["status"] == "pending"
    assert row["decided_by"] is None
