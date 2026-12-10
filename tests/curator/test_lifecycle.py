import asyncio
import json

import asyncpg
import pytest

from ocellio.core.nodes import create_node
from ocellio.curator import apply as A
from ocellio.curator import proposals as P
from ocellio.curator import service as S
from ocellio.curator.governance import GovernanceConfig, route
from ocellio.domain.errors import DomainError, PermissionDenied
from ocellio.domain.events import CreateNode
from ocellio.domain.ids import new_id


async def _n(pool, title):
    return await create_node(pool, CreateNode(title=title, context="dev"), actor="t")


async def _pair(pool):
    a = await _n(pool, "Alpha")
    b = await _n(pool, "Alpha (dup)")
    return a, b, {"into_id": a["id"], "from_id": b["id"]}


def _link_payload(a, b):
    return {"src_id": str(a["id"]), "dst_id": str(b["id"]), "label": "mentions"}


async def _direct_insert_pending(pool, *, action_type, payload, refs, context="dev"):
    """Insert a pending proposal BYPASSING create_proposal — simulates the legacy
    (pre-disjointness) state that insert-time enforcement now refuses to stage."""
    pid = new_id()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO proposals (id, action_type, payload, confidence, status, "
            "proposed_by, target_refs, context) VALUES ($1,$2,$3::jsonb,0.9,'pending',"
            "'legacy',$4,$5)",
            pid, action_type, json.dumps(payload, default=str), refs, context)
    return pid


# --------------------------------------------------------------------------- #
# proposals lifecycle
# --------------------------------------------------------------------------- #
async def test_create_and_get(pool):
    a, b, pl = await _pair(pool)
    p = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                                proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                                context="dev", rationale="dup")
    assert p["status"] == "pending" and p["action_type"] == "merge"
    got = await P.get_proposal(pool, p["id"])
    assert got["id"] == p["id"] and got["payload"]["into_id"] == str(a["id"])


async def test_dedupe_pending_is_order_insensitive(pool):
    a, b, pl = await _pair(pool)
    kw = dict(action_type="merge", payload=pl, confidence=0.9, proposed_by="consolidation",
              target_refs=[a["id"], b["id"]], context="dev")
    p1 = await P.create_proposal(pool, **kw)
    p2 = await P.create_proposal(pool, **kw)                       # identical → dedupe
    p3 = await P.create_proposal(pool, **{**kw, "target_refs": [b["id"], a["id"]]})  # swapped
    assert p1["id"] == p2["id"] == p3["id"]
    assert await P.count_proposals(pool, status="pending") == 1


async def test_list_filters(pool):
    a, b, pl = await _pair(pool)
    await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.9,
                            proposed_by="x", target_refs=[a["id"], b["id"]], context="dev")
    assert len(await P.list_proposals(pool, status="pending")) == 1
    assert len(await P.list_proposals(pool, status="rejected")) == 0
    assert len(await P.list_proposals(pool, context="other")) == 0


# --------------------------------------------------------------------------- #
# merge/link disjointness — insert-time enforcement + unique-index backstop
# --------------------------------------------------------------------------- #
async def test_concurrent_creates_yield_single_pending_row(pool):
    """4 concurrent create_proposal calls for the SAME link must yield exactly ONE
    pending row (advisory pair lock + ON CONFLICT on proposals_pending_uniq)."""
    a, b = await _n(pool, "Concurrent A"), await _n(pool, "Concurrent B")
    kw = dict(action_type="link", payload=_link_payload(a, b), confidence=0.85,
              proposed_by="linking", target_refs=[a["id"], b["id"]], context="dev")
    results = await asyncio.gather(*(P.create_proposal(pool, **kw) for _ in range(4)))
    assert all(r is not None for r in results)
    assert len({r["id"] for r in results}) == 1     # everyone got the SAME winner row
    assert await P.count_proposals(pool, status="pending") == 1


async def test_link_insert_blocked_while_merge_pending(pool):
    a, b, pl = await _pair(pool)
    await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                            proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                            context="dev")
    out = await P.create_proposal(
        pool, action_type="link", payload=_link_payload(a, b), confidence=0.85,
        proposed_by="linking", target_refs=[b["id"], a["id"]],  # swapped: set-keyed
        context="dev")
    assert out is None
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='link'") == 0


async def test_merge_insert_blocked_while_link_pending(pool):
    a, b, pl = await _pair(pool)
    await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                            confidence=0.85, proposed_by="linking",
                            target_refs=[a["id"], b["id"]], context="dev")
    out = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                                  proposed_by="consolidation",
                                  target_refs=[a["id"], b["id"]], context="dev")
    assert out is None
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM proposals WHERE action_type='merge'") == 0


async def test_cross_type_block_is_context_scoped(pool):
    """A pending merge in a DIFFERENT context must not block this context's link."""
    a, b, pl = await _pair(pool)
    await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                            proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                            context="other")
    out = await P.create_proposal(
        pool, action_type="link", payload=_link_payload(a, b), confidence=0.85,
        proposed_by="linking", target_refs=[a["id"], b["id"]], context="dev")
    assert out is not None and out["status"] == "pending"


async def test_submit_proposal_returns_none_when_blocked(pool):
    a, b, pl = await _pair(pool)
    await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                            proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                            context="dev")
    out = await S.submit_proposal(
        pool, action_type="link", payload=_link_payload(a, b), confidence=0.85,
        proposed_by="linking", target_refs=[a["id"], b["id"]], context="dev")
    assert out is None


async def test_pending_unique_index_blocks_direct_duplicate(pool):
    """The 0016 partial unique index is the DB-level backstop: a second identical
    pending row cannot exist even via raw SQL."""
    a, b = await _n(pool, "Uniq A"), await _n(pool, "Uniq B")
    refs = sorted([a["id"], b["id"]], key=str)
    await _direct_insert_pending(pool, action_type="link",
                                 payload=_link_payload(a, b), refs=refs)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _direct_insert_pending(pool, action_type="link",
                                     payload=_link_payload(a, b), refs=refs)


async def test_create_proposal_normalizes_ref_order(pool):
    """target_refs are stored sorted ascending so exact-array uniqueness equals
    set-uniqueness (mechanics already construct them ascending; this pins it)."""
    a, b = await _n(pool, "Order A"), await _n(pool, "Order B")
    hi, lo = sorted([str(a["id"]), str(b["id"])])[::-1]  # deliberately descending
    p = await P.create_proposal(
        pool, action_type="link", payload=_link_payload(a, b), confidence=0.85,
        proposed_by="linking", target_refs=[hi, lo], context="dev")
    assert p["target_refs"] == sorted(p["target_refs"])


# --------------------------------------------------------------------------- #
# merge/link disjointness — apply-time retract of the opposite pending proposal
# --------------------------------------------------------------------------- #
async def test_apply_merge_retracts_pending_link_for_pair(pool):
    a, b, pl = await _pair(pool)
    merge = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                                    proposed_by="consolidation",
                                    target_refs=[a["id"], b["id"]], context="dev")
    # contradictory pending link via direct SQL (legacy/violated state)
    link_id = await _direct_insert_pending(
        pool, action_type="link", payload=_link_payload(a, b), refs=[a["id"], b["id"]])
    # same pair, OTHER context: must survive the retract untouched
    other_id = await _direct_insert_pending(
        pool, action_type="link", payload=_link_payload(a, b),
        refs=[a["id"], b["id"]], context="other")
    await A.apply_proposal(pool, merge, decided_by="owner")
    link = await P.get_proposal(pool, link_id)
    assert link["status"] == "rejected"
    assert link["decided_by"] == "system:disjointness"
    assert (await P.get_proposal(pool, other_id))["status"] == "pending"


async def test_apply_link_retracts_pending_merge_for_pair(pool):
    a, b, pl = await _pair(pool)
    link = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                   confidence=0.85, proposed_by="linking",
                                   target_refs=[a["id"], b["id"]], context="dev")
    merge_id = await _direct_insert_pending(
        pool, action_type="merge", payload=pl, refs=[b["id"], a["id"]])  # swapped: set match
    applied = await A.apply_proposal(pool, link, decided_by="owner")
    assert applied["status"] == "approved"
    merge = await P.get_proposal(pool, merge_id)
    assert merge["status"] == "rejected"
    assert merge["decided_by"] == "system:disjointness"


# --------------------------------------------------------------------------- #
# governance
# --------------------------------------------------------------------------- #
def test_route_default_stages_everything():
    assert route("merge", 0.999) == "pending"


def test_route_threshold_gates_auto_apply():
    cfg = GovernanceConfig(auto_apply_thresholds={"merge": 0.9})
    assert route("merge", 0.95, cfg) == "auto_apply"
    assert route("merge", 0.80, cfg) == "pending"
    assert route("link", 0.99, cfg) == "pending"  # no threshold for other actions


# --------------------------------------------------------------------------- #
# apply / reject / revert
# --------------------------------------------------------------------------- #
async def test_apply_merge_merges_nodes(pool):
    a, b, pl = await _pair(pool)
    p = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.9,
                                proposed_by="c", target_refs=[a["id"], b["id"]], context="dev")
    out = await A.apply_proposal(pool, p, decided_by="owner")
    assert out["status"] == "approved" and out["payload"].get("applied_event_id")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "merged" and brow["merged_into"] == a["id"]


async def test_reject_changes_nothing(pool):
    a, b, pl = await _pair(pool)
    p = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.9,
                                proposed_by="c", target_refs=[a["id"], b["id"]], context="dev")
    out = await A.reject_proposal(pool, p["id"], "owner")
    assert out["status"] == "rejected"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active"


async def test_reject_refuses_non_pending_proposal(pool):
    """Bulk-reject race guard: a proposal already decided (here auto_applied) must
    NOT be overwritten to 'rejected' — reject_proposal guards on status='pending'
    and raises DomainError, leaving the applied merge (and the audit) intact."""
    a, b, pl = await _pair(pool)
    p = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                                proposed_by="consolidation",
                                target_refs=[a["id"], b["id"]], context="dev")
    applied = await A.apply_proposal(pool, p, decided_by="curator", status="auto_applied")
    assert applied["status"] == "auto_applied"
    with pytest.raises(DomainError, match="non-pending"):
        await A.reject_proposal(pool, p["id"], "owner")
    # unchanged: still auto_applied, and the merge still stands (not reverted)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "auto_applied"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "merged" and brow["merged_into"] == a["id"]


async def test_revert_applied_merge_restores(pool):
    a, b, pl = await _pair(pool)
    p = await P.create_proposal(pool, action_type="merge", payload=pl, confidence=0.9,
                                proposed_by="c", target_refs=[a["id"], b["id"]], context="dev")
    applied = await A.apply_proposal(pool, p, decided_by="owner")
    reverted = await A.revert_proposal(pool, applied, actor="owner")
    assert reverted["status"] == "reverted"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active" and brow["merged_into"] is None


async def test_apply_merge_touching_secret_requires_admin(pool):
    """Defense in depth: even a hand-crafted merge proposal touching a secret node
    is refused for a non-admin decider; an admin may apply it."""
    a = await create_node(pool, CreateNode(title="Secret A", kind="secret", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="Secret A dup", kind="secret", context="dev"), actor="t")
    p = await P.create_proposal(pool, action_type="merge",
                                payload={"into_id": a["id"], "from_id": b["id"]},
                                confidence=0.9, proposed_by="x",
                                target_refs=[a["id"], b["id"]], context="dev")
    with pytest.raises(PermissionDenied):
        await A.apply_proposal(pool, p, decided_by="u", decider_is_admin=False)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active"  # not merged
    out = await A.apply_proposal(pool, p, decided_by="admin", decider_is_admin=True)
    assert out["status"] == "approved"


async def test_revert_merge_touching_secret_requires_admin(pool):
    """AUTH-3 symmetry with apply: reverting an applied merge that touches a secret
    node is refused for a non-admin; an admin may revert it."""
    a = await create_node(pool, CreateNode(title="Secret R", kind="secret", context="dev"), actor="t")
    b = await create_node(pool, CreateNode(title="Secret R dup", kind="secret", context="dev"), actor="t")
    p = await P.create_proposal(pool, action_type="merge",
                                payload={"into_id": a["id"], "from_id": b["id"]},
                                confidence=0.9, proposed_by="x",
                                target_refs=[a["id"], b["id"]], context="dev")
    applied = await A.apply_proposal(pool, p, decided_by="admin", decider_is_admin=True)
    with pytest.raises(PermissionDenied):
        await A.revert_proposal(pool, applied, actor="u", decider_is_admin=False)
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"   # still applied
    reverted = await A.revert_proposal(pool, applied, actor="admin", decider_is_admin=True)
    assert reverted["status"] == "reverted"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active"


async def test_apply_unknown_action_raises_and_stays_pending(pool):
    a, b, pl = await _pair(pool)
    # "split" is not yet implemented (merge=S3-A, link=S3-B are); apply must raise.
    p = await P.create_proposal(pool, action_type="split", payload={}, confidence=0.9,
                                proposed_by="c", target_refs=[a["id"], b["id"]], context="dev")
    with pytest.raises(NotImplementedError):
        await A.apply_proposal(pool, p, decided_by="owner")
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


# --------------------------------------------------------------------------- #
# service (governance orchestration)
# --------------------------------------------------------------------------- #
async def test_submit_default_is_pending(pool):
    a, b, pl = await _pair(pool)
    p = await S.submit_proposal(pool, action_type="merge", payload=pl, confidence=0.999,
                                proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                                context="dev")
    assert p["status"] == "pending"


async def test_submit_auto_applies_above_threshold(pool):
    a, b, pl = await _pair(pool)
    cfg = GovernanceConfig(auto_apply_thresholds={"merge": 0.9})
    p = await S.submit_proposal(pool, action_type="merge", payload=pl, confidence=0.95,
                                proposed_by="consolidation", target_refs=[a["id"], b["id"]],
                                context="dev", config=cfg)
    assert p["status"] == "auto_applied"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "merged"
