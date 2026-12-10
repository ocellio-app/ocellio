"""apply/revert must mutate the projection AND record the decision in ONE
transaction. A failure while recording the decision (simulated by patching
set_decided to raise) must roll the projection change back — never leaving a
half-applied edge / merge / revert with the proposal still pending or approved.

Regression guard for the pre-fix state where the event-sourced branches (merge,
link) and revert_proposal called merge_nodes / create_edge / revert_event on the
POOL — each committing its OWN transaction — before set_decided ran separately.
The non-event-sourced alias/promote branches were already single-transaction."""
import asyncio

import pytest

from ocellio.core.nodes import create_node
from ocellio.curator import apply as A
from ocellio.curator import proposals as P
from ocellio.domain.events import CreateNode


async def _n(pool, title):
    return await create_node(pool, CreateNode(title=title, context="dev"), actor="t")


def _link_payload(a, b):
    return {"src_id": str(a["id"]), "dst_id": str(b["id"]), "label": "mentions"}


async def _boom(*args, **kwargs):
    raise RuntimeError("decision write failed mid-apply")


async def test_apply_merge_is_atomic_when_decision_fails(pool, monkeypatch):
    a, b = await _n(pool, "Alpha"), await _n(pool, "Alpha dup")
    p = await P.create_proposal(pool, action_type="merge",
                                payload={"into_id": a["id"], "from_id": b["id"]},
                                confidence=0.9, proposed_by="c",
                                target_refs=[a["id"], b["id"]], context="dev")
    monkeypatch.setattr(P, "set_decided", _boom)
    with pytest.raises(RuntimeError):
        await A.apply_proposal(pool, p, decided_by="owner")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow(
            "SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
        merged_events = await conn.fetchval(
            "SELECT count(*) FROM events WHERE event_type='node_merged'")
    assert brow["status"] == "active"          # merge rolled back, not half-applied
    assert brow["merged_into"] is None
    assert merged_events == 0                   # the node_merged event rolled back too
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


async def test_apply_link_is_atomic_when_decision_fails(pool, monkeypatch):
    a, b = await _n(pool, "L A"), await _n(pool, "L B")
    p = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                confidence=0.85, proposed_by="linking",
                                target_refs=[a["id"], b["id"]], context="dev")
    monkeypatch.setattr(P, "set_decided", _boom)
    with pytest.raises(RuntimeError):
        await A.apply_proposal(pool, p, decided_by="owner")
    async with pool.acquire() as conn:
        edges = await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id=$1 AND dst_id=$2 "
            "AND valid_to IS NULL", a["id"], b["id"])
        edge_events = await conn.fetchval(
            "SELECT count(*) FROM events WHERE event_type='edge_created'")
    assert edges == 0                           # no half-applied edge
    assert edge_events == 0                      # edge_created event rolled back
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


async def test_revert_is_atomic_when_decision_fails(pool, monkeypatch):
    a, b = await _n(pool, "R A"), await _n(pool, "R A dup")
    p = await P.create_proposal(pool, action_type="merge",
                                payload={"into_id": a["id"], "from_id": b["id"]},
                                confidence=0.9, proposed_by="c",
                                target_refs=[a["id"], b["id"]], context="dev")
    applied = await A.apply_proposal(pool, p, decided_by="owner")   # b merged into a
    monkeypatch.setattr(P, "set_decided", _boom)
    with pytest.raises(RuntimeError):
        await A.revert_proposal(pool, applied, actor="owner")
    async with pool.acquire() as conn:
        brow = await conn.fetchrow(
            "SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
        revert_events = await conn.fetchval(
            "SELECT count(*) FROM events WHERE event_type='revert'")
    assert brow["status"] == "merged"           # revert rolled back — still merged
    assert brow["merged_into"] == a["id"]
    assert revert_events == 0                    # the revert event rolled back too
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"  # still applied


# --------------------------------------------------------------------------- #
# idempotent apply — a retried/concurrent approve must not double-apply the link
# (merge is incidentally protected by its FOR UPDATE node locks; link is not, so
# without a proposal-row lock a retried decide_proposal(approve) duplicates the edge)
# --------------------------------------------------------------------------- #
async def test_apply_link_retried_creates_single_edge(pool):
    a, b = await _n(pool, "Retry A"), await _n(pool, "Retry B")
    p = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                confidence=0.85, proposed_by="linking",
                                target_refs=[a["id"], b["id"]], context="dev")
    first = await A.apply_proposal(pool, p, decided_by="owner")
    second = await A.apply_proposal(pool, p, decided_by="owner")   # retry w/ stale dict
    assert first["status"] == "approved" and second["status"] == "approved"
    async with pool.acquire() as conn:
        edges = await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id=$1 AND dst_id=$2 "
            "AND valid_to IS NULL", a["id"], b["id"])
    assert edges == 1                            # NOT 2


async def test_apply_link_concurrent_approve_creates_single_edge(pool):
    a, b = await _n(pool, "Conc A"), await _n(pool, "Conc B")
    p = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                confidence=0.85, proposed_by="linking",
                                target_refs=[a["id"], b["id"]], context="dev")
    await asyncio.gather(
        A.apply_proposal(pool, p, decided_by="owner"),
        A.apply_proposal(pool, p, decided_by="owner"),
        return_exceptions=True)
    async with pool.acquire() as conn:
        edges = await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id=$1 AND dst_id=$2 "
            "AND valid_to IS NULL", a["id"], b["id"])
    assert edges == 1                            # serialized on the proposal-row lock
