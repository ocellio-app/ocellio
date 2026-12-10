"""S3-D scan side: run_retrieval_feedback_scan — proposes weak links for frequently
co-retrieved BUT unlinked pairs; excludes linked/decided/secret/merge-band; idempotent."""
import math

from ocellio.core.edges import create_edge
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.curator.apply import reject_proposal
from ocellio.curator.linking import DEFAULT_LINK_LABEL
from ocellio.curator.retrieval_feedback import (
    run_retrieval_feedback_scan,
    scan_retrieval_candidates,
)
from ocellio.domain.events import CreateEdge, CreateNode
from ocellio.retrieval.feedback import record_co_retrieval


async def _n(pool, title, kind=None, context="dev"):
    return await create_node(pool, CreateNode(title=title, kind=kind, context=context), actor="t")


def _unit_vec(cos: float, dim: int = 1024) -> str:
    v = [0.0] * dim
    v[0] = cos
    v[1] = math.sqrt(max(0.0, 1.0 - cos * cos))
    return "[" + ",".join(repr(x) for x in v) + "]"


async def _embed(pool, node_id, cos: float):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO embeddings (node_id, model, vector, content_hash, updated_at) "
            "VALUES ($1,'stub',$2::vector,'manual',now()) "
            "ON CONFLICT (node_id) DO UPDATE SET vector=$2::vector",
            node_id, _unit_vec(cos))


async def _co(pool, a, b, n, context="dev"):
    for _ in range(n):
        await record_co_retrieval(pool, [(a["id"], context), (b["id"], context)])


async def test_high_count_unlinked_pair_proposed(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 3)
    props = await run_retrieval_feedback_scan(pool, min_count=3)
    assert len(props) == 1
    p = props[0]
    assert p["action_type"] == "link" and p["status"] == "pending"
    assert p["payload"]["label"] == DEFAULT_LINK_LABEL
    assert p["proposed_by"] == "retrieval-feedback"
    assert {p["payload"]["src_id"], p["payload"]["dst_id"]} == {str(a["id"]), str(b["id"])}
    assert p["payload"]["src_id"] < p["payload"]["dst_id"]   # deterministic direction


async def test_below_min_count_not_proposed(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 2)
    assert await scan_retrieval_candidates(pool, min_count=3) == []
    assert await run_retrieval_feedback_scan(pool, min_count=3) == []


async def test_already_linked_pair_excluded(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                       label="depends_on", context="dev"), actor="t")
    assert await scan_retrieval_candidates(pool, min_count=3) == []   # active edge → skip


async def test_decided_link_proposal_not_reproposed(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    p = (await run_retrieval_feedback_scan(pool, min_count=3))[0]
    await reject_proposal(pool, p["id"], "admin")
    again = await run_retrieval_feedback_scan(pool, min_count=3)      # must not resurface
    assert again == []
    assert await P.count_proposals(pool, status="pending") == 0


async def test_secret_node_excluded(pool):
    a = await _n(pool, "normal")
    s = await _n(pool, "creds", kind="secret")
    await _co(pool, a, s, 5)
    assert await scan_retrieval_candidates(pool, min_count=3) == []   # secret guard


async def test_idempotent_dedup(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    await run_retrieval_feedback_scan(pool, min_count=3)
    await run_retrieval_feedback_scan(pool, min_count=3)
    assert await P.count_proposals(pool, status="pending") == 1       # target_refs dedup


async def test_merge_band_title_pair_excluded(pool):
    """A co-retrieved pair that is a CONSOLIDATION title near-dup must NOT also get a
    link proposal (disjointness with S3-A merge)."""
    a = await _n(pool, "Quarterly report draft final version")
    b = await _n(pool, "Quarterly report draft final version copy")  # title trgm high
    await _co(pool, a, b, 5)
    assert await scan_retrieval_candidates(pool, min_count=3) == []


async def test_merge_band_embedding_pair_excluded(pool):
    """Distinct titles (title gate passes) but embedding cosine in the merge band
    (>= 0.92) → excluded so it is never both merged and linked."""
    a = await _n(pool, "Photosynthesis overview")
    b = await _n(pool, "Cellular respiration primer")   # low title trgm
    await _embed(pool, a["id"], 1.0)
    await _embed(pool, b["id"], 0.95)                    # cosine 0.95 >= merge_thresh 0.92
    await _co(pool, a, b, 5)
    assert await scan_retrieval_candidates(pool, min_count=3) == []


async def test_inband_embedding_pair_still_proposed(pool):
    """Distinct titles + embedding cosine BELOW the merge band (related, not dup) →
    still a valid co-retrieval link candidate."""
    a = await _n(pool, "Photosynthesis overview")
    b = await _n(pool, "Cellular respiration primer")
    await _embed(pool, a["id"], 1.0)
    await _embed(pool, b["id"], 0.70)                    # 0.70 < merge_thresh → eligible
    await _co(pool, a, b, 5)
    cands = await scan_retrieval_candidates(pool, min_count=3)
    assert len(cands) == 1


async def test_archived_node_excluded(pool):
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET status='archived' WHERE id=$1", b["id"])
    assert await scan_retrieval_candidates(pool, min_count=3) == []   # only active pairs


async def test_pending_merge_blocks_link(pool):
    """Disjointness: a pair with a PENDING merge proposal (e.g. it drifted into the merge
    band after a link was eligible) must NOT also get a link proposal (review finding #3)."""
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    await P.create_proposal(
        pool, action_type="merge",
        payload={"into_id": str(a["id"]), "from_id": str(b["id"])},
        confidence=0.95, proposed_by="consolidation",
        target_refs=[a["id"], b["id"]], context="dev")
    assert await scan_retrieval_candidates(pool, min_count=3) == []


async def test_edge_in_other_context_does_not_block(pool):
    """The edge anti-join is context-scoped: an active edge in a DIFFERENT context must
    not suppress a link proposal here (review finding #2)."""
    a, b = await _n(pool, "A"), await _n(pool, "B")
    await _co(pool, a, b, 5)
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"],
                                       label="depends_on", context="other"), actor="t")
    cands = await scan_retrieval_candidates(pool, min_count=3)
    assert len(cands) == 1   # the 'other'-context edge is ignored for the 'dev' pair
