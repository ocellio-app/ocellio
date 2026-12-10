"""apply_proposal(link) must re-check node status at apply time so it never
anchors an active edge on a tombstone. A link proposal raised while both
endpoints were active but APPROVED only AFTER one endpoint was merged/archived
must be rejected cleanly (InvalidOperation) and leave NO active edge — the edges
FK is satisfied by the retained tombstone row, so nothing else would stop it.

Mirrors the merge branch, where merge_nodes raises InvalidOperation on a
non-active endpoint. Regression guard for the prod-audit finding where the link
branch fetched only `kind` (never `status`) for its endpoints."""
import pytest

from ocellio.core.merge import merge_nodes
from ocellio.core.nodes import archive_node, create_node
from ocellio.curator import apply as A
from ocellio.curator import proposals as P
from ocellio.domain.errors import InvalidOperation
from ocellio.domain.events import CreateNode


async def _n(pool, title):
    return await create_node(pool, CreateNode(title=title, context="dev"), actor="t")


def _link_payload(a, b):
    return {"src_id": str(a["id"]), "dst_id": str(b["id"]), "label": "mentions"}


async def _active_edges(pool, a, b):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM edges WHERE src_id=$1 AND dst_id=$2 "
            "AND valid_to IS NULL", a["id"], b["id"])


async def test_apply_link_to_archived_node_is_rejected(pool):
    a, b = await _n(pool, "Link A"), await _n(pool, "Link B")
    p = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                confidence=0.85, proposed_by="linking",
                                target_refs=[a["id"], b["id"]], context="dev")
    # b is archived AFTER the proposal was raised, BEFORE it is approved.
    await archive_node(pool, b["id"], expected_version=b["version"], actor="t")
    with pytest.raises(InvalidOperation):
        await A.apply_proposal(pool, p, decided_by="owner")
    assert await _active_edges(pool, a, b) == 0        # no edge anchored on a tombstone
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"  # txn rolled back


async def test_apply_link_to_merged_node_is_rejected(pool):
    a, b, c = await _n(pool, "M A"), await _n(pool, "M B"), await _n(pool, "M C")
    p = await P.create_proposal(pool, action_type="link", payload=_link_payload(a, b),
                                confidence=0.85, proposed_by="linking",
                                target_refs=[a["id"], b["id"]], context="dev")
    # b is merged into c AFTER the proposal was raised, BEFORE it is approved.
    await merge_nodes(pool, into_id=c["id"], from_id=b["id"], actor="t")
    with pytest.raises(InvalidOperation):
        await A.apply_proposal(pool, p, decided_by="owner")
    assert await _active_edges(pool, a, b) == 0        # no edge anchored on a tombstone
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"  # txn rolled back
